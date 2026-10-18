# SPDX-License-Identifier: AGPL-3.0-only
"""ARI 客户端测试。用 httpx 的 MockTransport 拦住请求，不需要真的 Asterisk。"""

from __future__ import annotations

import httpx
import pytest

from voice_gateway.ari import (
    CHANNEL_VAR_UUID,
    MEDIA_CONTEXT,
    AriClient,
    AriError,
    IncomingCall,
    parse_stasis_start,
)


class Recorder:
    """记录所有出站请求，并按路径返回预设响应。"""

    def __init__(self, responses: dict[str, httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.responses = responses or {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for suffix, response in self.responses.items():
            if request.url.path.endswith(suffix):
                return response
        return httpx.Response(204)

    def last(self) -> httpx.Request:
        return self.requests[-1]


@pytest.fixture
def client_factory():
    created: list[AriClient] = []

    def _make(recorder: Recorder) -> AriClient:
        client = AriClient("http://ari.test:8088/ari", "user", "pw")
        client._http = httpx.AsyncClient(
            base_url="http://ari.test:8088/ari",
            auth=("user", "pw"),
            transport=httpx.MockTransport(recorder.handler),
        )
        created.append(client)
        return client

    yield _make


class TestParseDtmf:
    """按键只能走 ARI —— AudioSocket 只转发音频帧。"""

    def test_extracts_channel_and_digit(self):
        from voice_gateway.ari import parse_dtmf

        assert parse_dtmf(
            {"type": "ChannelDtmfReceived", "digit": "1", "channel": {"id": "chan-7"}}
        ) == ("chan-7", "1")

    def test_ignores_other_events(self):
        from voice_gateway.ari import parse_dtmf

        assert parse_dtmf({"type": "StasisStart", "channel": {"id": "c"}}) is None

    def test_missing_digit_is_ignored(self):
        from voice_gateway.ari import parse_dtmf

        assert parse_dtmf({"type": "ChannelDtmfReceived", "channel": {"id": "c"}}) is None

    def test_missing_channel_is_ignored(self):
        from voice_gateway.ari import parse_dtmf

        assert parse_dtmf({"type": "ChannelDtmfReceived", "digit": "1"}) is None

    def test_star_and_hash_survive(self):
        from voice_gateway.ari import parse_dtmf

        for key in ("*", "#"):
            assert parse_dtmf(
                {"type": "ChannelDtmfReceived", "digit": key, "channel": {"id": "c"}}
            ) == ("c", key)


class TestParseStasisStart:
    def test_extracts_caller_and_args(self):
        call = parse_stasis_start(
            {
                "type": "StasisStart",
                "args": ["announce", "task-42"],
                "channel": {
                    "id": "chan-1",
                    "caller": {"number": "1000", "name": "Shang"},
                },
            }
        )
        assert call == IncomingCall(
            channel_id="chan-1",
            caller_number="1000",
            caller_name="Shang",
            app_args=("announce", "task-42"),
        )

    def test_ignores_other_event_types(self):
        assert parse_stasis_start({"type": "StasisEnd", "channel": {"id": "x"}}) is None

    def test_tolerates_missing_caller_fields(self):
        call = parse_stasis_start({"type": "StasisStart", "channel": {"id": "c"}})
        assert call is not None
        assert call.caller_number == ""
        assert call.app_args == ()

    def test_inbound_call_is_not_an_announcement(self):
        call = parse_stasis_start(
            {"type": "StasisStart", "channel": {"id": "c", "caller": {"number": "1000"}}}
        )
        assert call is not None
        assert call.is_outbound_announcement is False
        assert call.task_id is None

    def test_announcement_carries_task_id(self):
        call = parse_stasis_start(
            {"type": "StasisStart", "args": ["announce", "abc123"], "channel": {"id": "c"}}
        )
        assert call is not None
        assert call.is_outbound_announcement is True
        assert call.task_id == "abc123"

    def test_announcement_without_task_id(self):
        call = parse_stasis_start(
            {"type": "StasisStart", "args": ["announce"], "channel": {"id": "c"}}
        )
        assert call is not None
        assert call.is_outbound_announcement is True
        assert call.task_id is None


class TestRestCalls:
    async def test_set_channel_var(self, client_factory):
        rec = Recorder()
        client = client_factory(rec)
        await client.set_channel_var("chan-1", "AS_UUID", "abc")

        req = rec.last()
        assert req.method == "POST"
        assert req.url.path == "/ari/channels/chan-1/variable"
        assert req.url.params["variable"] == "AS_UUID"
        assert req.url.params["value"] == "abc"

    async def test_continue_targets_the_media_context(self, client_factory):
        rec = Recorder()
        client = client_factory(rec)
        await client.continue_in_dialplan("chan-1")

        req = rec.last()
        assert req.url.path == "/ari/channels/chan-1/continue"
        assert req.url.params["context"] == MEDIA_CONTEXT
        assert req.url.params["extension"] == "s"
        assert req.url.params["priority"] == "1"

    async def test_hand_off_sets_var_then_continues(self, client_factory):
        rec = Recorder()
        client = client_factory(rec)
        call_uuid = await client.hand_off_to_audiosocket("chan-7")

        assert len(rec.requests) == 2
        first, second = rec.requests
        assert first.url.path.endswith("/variable")
        assert first.url.params["variable"] == CHANNEL_VAR_UUID
        assert first.url.params["value"] == call_uuid
        assert second.url.path.endswith("/continue")

        # 必须是合法 UUID —— AudioSocket 握手帧里要按 16 字节解析
        import uuid as uuid_mod

        assert str(uuid_mod.UUID(call_uuid)) == call_uuid

    async def test_each_handoff_gets_a_fresh_uuid(self, client_factory):
        client = client_factory(Recorder())
        first = await client.hand_off_to_audiosocket("a")
        second = await client.hand_off_to_audiosocket("b")
        assert first != second

    async def test_originate_sends_app_and_args(self, client_factory):
        rec = Recorder({"/channels": httpx.Response(200, json={"id": "out-9"})})
        client = client_factory(rec)
        channel_id = await client.originate(
            "PJSIP/1000", app_args=("announce", "task-1"), caller_id="agent"
        )

        assert channel_id == "out-9"
        req = rec.last()
        assert req.method == "POST"
        assert req.url.params["endpoint"] == "PJSIP/1000"
        assert req.url.params["app"] == "speech2agent"
        assert req.url.params["appArgs"] == "announce,task-1"
        assert req.url.params["callerId"] == "agent"

    async def test_originate_omits_caller_id_when_absent(self, client_factory):
        rec = Recorder({"/channels": httpx.Response(200, json={"id": "x"})})
        client = client_factory(rec)
        await client.originate("PJSIP/1000")
        assert "callerId" not in rec.last().url.params

    async def test_hangup_ignores_already_gone_channel(self, client_factory):
        rec = Recorder({"/channels/chan-1": httpx.Response(404, text="Channel not found")})
        client = client_factory(rec)
        await client.hangup("chan-1")  # 不应抛异常

    async def test_hangup_propagates_real_errors(self, client_factory):
        rec = Recorder({"/channels/chan-1": httpx.Response(500, text="boom")})
        client = client_factory(rec)
        with pytest.raises(AriError, match="500"):
            await client.hangup("chan-1")

    async def test_bad_credentials_raise(self, client_factory):
        rec = Recorder({"/asterisk/info": httpx.Response(401, text="Unauthorized")})
        client = client_factory(rec)
        with pytest.raises(AriError, match="401"):
            await client.info()

    async def test_channel_ids_are_url_escaped(self, client_factory):
        rec = Recorder()
        client = client_factory(rec)
        await client.answer("PJSIP/1000-00000001")
        # 通道 id 含斜杠，必须转义否则会被当成路径分隔符
        assert "PJSIP%2F1000-00000001" in str(rec.last().url)
