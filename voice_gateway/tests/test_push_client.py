# SPDX-License-Identifier: AGPL-3.0-only
"""中继客户端（2026-12-05，设计 §1.1 / §2.2）：签名、错误码映射、时钟偏差重试、熔断。

全部走 ``httpx.MockTransport``，不碰任何真服务器。和中继逐字节对得上的那部分在
``test_push_vectors.py``（读 ``relay/testvectors/v1.json``）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re

import httpx
import pytest

from voice_gateway.push import (
    DeviceRecord,
    PushRinger,
    PushStore,
    RelayClient,
    auth_fingerprint,
    check_relay_url,
    pairing_fingerprint,
    parse_register,
    signature,
)

SECRET = base64.urlsafe_b64encode(bytes(range(32))).rstrip(b"=").decode()
RELAY = "https://relay.example"
AUTH_RE = re.compile(r"^S2A1 ts=(\d+), nonce=([A-Za-z0-9_-]+), sig=([A-Za-z0-9_-]+)$")


def _ok(_req):
    return httpx.Response(200, json={"ok": True, "apns_id": "abc"}, headers={"S2A-Relay": "1"})


def _client(handler, **kw) -> RelayClient:
    return RelayClient(transport=httpx.MockTransport(handler), **kw)


async def _push(client, **kw):
    params = {"kind": "ring", "reason": "ring", "data": {"t": "t1", "r": "t1.abcdef"}}
    params.update(kw)
    return await client.push(RELAY, "h1.k1.HANDLE", SECRET, **params)


def _verify(request: httpx.Request, secret: str = SECRET) -> tuple[int, str]:
    match = AUTH_RE.match(request.headers["Authorization"])
    assert match, request.headers["Authorization"]
    ts, nonce, sig = match.groups()
    key = base64.urlsafe_b64decode(secret + "=" * (-len(secret) % 4))
    msg = f"s2a-push-v1\n{ts}\n{nonce}\n{hashlib.sha256(request.content).hexdigest()}".encode()
    expected = base64.urlsafe_b64encode(hmac.new(key, msg, hashlib.sha256).digest()).rstrip(b"=")
    assert sig == expected.decode()
    assert len(base64.urlsafe_b64decode(nonce + "=" * (-len(nonce) % 4))) == 16
    return int(ts), nonce


class TestSigning:
    async def test_request_is_signed_over_the_exact_bytes(self):
        seen = []

        def handler(req):
            seen.append(req)
            return _ok(req)

        client = _client(handler, clock=lambda: 1_700_000_000.4)
        result = await _push(client)
        assert result.ok and result.apns_id == "abc"
        req = seen[0]
        assert req.method == "POST" and str(req.url) == RELAY + "/v1/push"
        assert req.headers["Content-Type"] == "application/json"
        ts, _ = _verify(req)
        assert ts == 1_700_000_000
        body = json.loads(req.content)
        assert body == {
            "v": 1,
            "handle": "h1.k1.HANDLE",
            "kind": "ring",
            "reason": "ring",
            "data": {"t": "t1", "r": "t1.abcdef"},
        }

    def test_signature_matches_spec_formula(self):
        body = b'{"v":1}'
        key = bytes(range(32))
        msg = b"s2a-push-v1\n123\nNONCE\n" + hashlib.sha256(body).hexdigest().encode()
        want = base64.urlsafe_b64encode(hmac.new(key, msg, hashlib.sha256).digest()).rstrip(b"=")
        assert signature(SECRET, 123, "NONCE", body) == want.decode()

    def test_pairing_fingerprint(self):
        want = base64.urlsafe_b64encode(
            hmac.new(bytes(range(32)), b"s2a-ring-g", hashlib.sha256).digest()
        ).rstrip(b"=")[:11]
        assert pairing_fingerprint(SECRET) == want.decode()

    async def test_nonce_is_fresh_each_request(self):
        nonces = []

        def handler(req):
            nonces.append(_verify(req)[1])
            return _ok(req)

        client = _client(handler)
        await _push(client)
        await _push(client)
        assert nonces[0] != nonces[1]


class TestErrorMapping:
    @pytest.mark.parametrize(
        "status, code, invalidates, bug",
        [
            (400, "bad_request", False, True),
            (400, "bad_data", False, True),
            (401, "bad_signature", True, False),
            (401, "handle_invalid", True, False),
            (401, "handle_expired", True, False),
            (409, "wrong_kind", False, True),
            (410, "unregistered", True, False),
            (410, "bad_token", True, False),
            (410, "token_not_for_topic", True, False),
            (413, "payload_too_large", False, True),
            (503, "apns_unavailable", False, False),
            (504, "apns_timeout", False, False),
        ],
    )
    async def test_codes(self, status, code, invalidates, bug):
        client = _client(lambda req: httpx.Response(status, json={"error": {"code": code}}))
        result = await _push(client)
        assert not result.ok
        assert (result.status, result.code) == (status, code)
        assert result.invalidates_handle is invalidates
        assert result.is_bug is bug

    async def test_rate_limited_reads_retry_after(self):
        client = _client(
            lambda req: httpx.Response(
                429, json={"error": {"code": "rate_limited", "scope": "token"}}, headers={"Retry-After": "42"}
            )
        )
        result = await _push(client)
        assert result.status == 429 and result.retry_after == 42.0
        body_wins = _client(
            lambda req: httpx.Response(429, json={"error": {"code": "rate_limited", "retry_after": 7}})
        )
        assert (await _push(body_wins)).retry_after == 7.0

    async def test_200_without_ok_is_not_success(self):
        client = _client(lambda req: httpx.Response(200, text="hello"))
        result = await _push(client)
        assert not result.ok and result.code == "bad_response"

    async def test_network_error(self):
        def handler(req):
            raise httpx.ConnectError("nope")

        result = await _push(_client(handler))
        assert not result.ok and result.status is None and result.code.startswith("network")


class TestClockSkew:
    async def test_retries_once_with_the_server_offset_and_keeps_it(self):
        server_time = 1_700_000_500
        stamps = []

        def handler(req):
            ts, _ = _verify(req)
            stamps.append(ts)
            if abs(ts - server_time) > 120:
                return httpx.Response(401, json={"error": {"code": "clock_skew", "server_time": server_time}})
            return _ok(req)

        client = _client(handler, clock=lambda: 1_700_000_000.0)
        assert (await _push(client)).ok
        assert stamps == [1_700_000_000, 1_700_000_500]
        assert (await _push(client)).ok
        assert stamps[-1] == 1_700_000_500, "偏差记住了，下一次直接用校正后的时间"
        assert len(stamps) == 3

    async def test_only_one_retry(self):
        calls = []

        def handler(req):
            calls.append(req)
            return httpx.Response(401, json={"error": {"code": "clock_skew", "server_time": 5}})

        result = await _push(_client(handler, clock=lambda: 1_700_000_000.0))
        assert result.code == "clock_skew" and len(calls) == 2

    async def test_no_server_time_no_retry(self):
        calls = []

        def handler(req):
            calls.append(req)
            return httpx.Response(401, json={"error": {"code": "clock_skew"}})

        await _push(_client(handler))
        assert len(calls) == 1


class TestCircuitBreaker:
    async def test_three_transient_failures_open_for_a_minute(self):
        calls = []
        mono = [100.0]

        def handler(req):
            calls.append(req)
            return httpx.Response(503, json={"error": {"code": "apns_unavailable"}})

        client = _client(handler, monotonic=lambda: mono[0])
        for _ in range(3):
            await _push(client)
        assert len(calls) == 3
        skipped = await _push(client)
        assert skipped.code == "circuit_open" and len(calls) == 3
        mono[0] += 61
        await _push(client)
        assert len(calls) == 4, "60 秒后再试"

    async def test_success_or_4xx_resets_the_count(self):
        answers = iter([503, 503, 200, 503, 503, 410, 503, 503])
        calls = []

        def handler(req):
            calls.append(req)
            status = next(answers)
            if status == 200:
                return _ok(req)
            return httpx.Response(status, json={"error": {"code": "x"}})

        client = _client(handler)
        for _ in range(8):
            result = await _push(client)
            assert result.code != "circuit_open"
        assert len(calls) == 8

    async def test_breaker_is_per_host(self):
        def handler(req):
            if req.url.host == "down.example":
                raise httpx.ConnectError("x")
            return _ok(req)

        client = _client(handler)
        for _ in range(3):
            await client.push("https://down.example", "h", SECRET, kind="ring", reason="ring", data={})
        assert client.circuit_open("https://down.example")
        assert (await _push(client)).ok


class TestRelayUrl:
    @pytest.mark.parametrize(
        "url, kw, ok, why",
        [
            ("https://relay.example", {}, True, None),
            ("https://relay.example/prefix/", {}, True, None),
            ("http://relay.example", {}, False, "not_https"),
            ("http://127.0.0.1:8787", {}, False, "not_https"),
            ("http://127.0.0.1:8787", {"allow_insecure": True}, True, None),
            ("http://relay.example", {"allow_insecure": True}, False, "not_https"),
            ("ftp://relay.example", {}, False, "not_https"),
            ("https://relay.example?x=1", {}, False, "bad_url"),
            ("https://user:pw@relay.example", {}, False, "bad_url"),
            ("", {}, False, "bad_url"),
            (42, {}, False, "bad_url"),
            ("https://relay.example", {"allowed_hosts": ["other.example"]}, False, "host_not_allowed"),
            ("https://Relay.Example", {"allowed_hosts": ["relay.example"]}, True, None),
            ("https://relay.example:8443", {"allowed_hosts": ["relay.example:8443"]}, True, None),
        ],
    )
    def test_matrix(self, url, kw, ok, why):
        value, reason = check_relay_url(url, **kw)
        assert (value is not None) is ok
        assert reason == why


class TestRegisterFrame:
    def _msg(self, **kw):
        msg = {
            "type": "push_register",
            "relay": RELAY,
            "env": "production",
            "mode": "ring",
            "alert_ok": True,
            "handles": [{"kind": "voip", "handle": "h1.k2.AbC-_", "secret": SECRET}],
            "app": "1.2 (183)",
        }
        msg.update(kw)
        return msg

    def test_valid(self):
        reg, state, why = parse_register(self._msg())
        assert reg is not None and state is None and why is None
        assert reg.handles == {"voip": {"handle": "h1.k2.AbC-_", "secret": SECRET}}
        assert reg.app == "1.2 (183)"

    @pytest.mark.parametrize(
        "change",
        [
            {"env": "dev"},
            {"mode": "loud"},
            {"alert_ok": "yes"},
            {"handles": "x"},
            {"handles": [{"kind": "sms", "handle": "h", "secret": SECRET}]},
            {"handles": [{"kind": "voip", "handle": "x" * 513, "secret": SECRET}]},
            {"handles": [{"kind": "voip", "handle": "h1 k", "secret": SECRET}]},
            {"handles": [{"kind": "voip", "handle": "h", "secret": "s" * 65}]},
            {"handles": [{"kind": "voip", "handle": "h", "secret": "short"}]},
            {"handles": [{"kind": "voip", "handle": "h", "secret": SECRET}] * 2},
            {"handles": [{"kind": "voip", "handle": "h", "secret": SECRET}] * 3},
            {"relay": "not a url"},
        ],
    )
    def test_bad_frames_are_dropped_without_state(self, change):
        reg, state, _ = parse_register(self._msg(**change))
        assert reg is None and state is None

    def test_refused_relay(self):
        reg, state, why = parse_register(self._msg(relay="http://relay.example"))
        assert reg is None and state == "relay_refused" and why == "not_https"


class TestRingerResultHandling:
    def _ringer(self, tmp_path, handler, *, handles=None, mode="ring"):
        store = PushStore(tmp_path / "devices.json", auth=auth_fingerprint(""))
        store.upsert(
            "dev-12345678",
            DeviceRecord(
                relay=RELAY,
                env="production",
                mode=mode,
                alert_ok=True,
                handles=handles
                or {
                    "voip": {"handle": "h1.k.V", "secret": SECRET},
                    "alert": {"handle": "h1.k.A", "secret": SECRET},
                },
                auth=auth_fingerprint(""),
                registered_at=0,
                last_seen=__import__("time").time(),
            ),
        )
        return PushRinger(store, _client(handler))

    async def test_410_drops_that_kind(self, tmp_path):
        ringer = self._ringer(tmp_path, lambda req: httpx.Response(410, json={"error": {"code": "unregistered"}}))
        assert await ringer.ring("dev-12345678", "t1", "t1.aaaaaa") is False
        record = ringer.store.get("dev-12345678")
        assert record.kinds == ["alert"] and record.status == "invalid"

    async def test_429_skips_device(self, tmp_path):
        ringer = self._ringer(
            tmp_path, lambda req: httpx.Response(429, json={"error": {"code": "rate_limited", "retry_after": 30}})
        )
        assert ringer.has_active_devices()
        await ringer.ring("dev-12345678", "t1", "t1.aaaaaa")
        assert not ringer.has_active_devices()

    async def test_ring_payload_carries_no_content(self, tmp_path):
        bodies = []

        def handler(req):
            bodies.append(json.loads(req.content))
            return _ok(req)

        ringer = self._ringer(tmp_path, handler, handles={"alert": {"handle": "h1.k.A", "secret": SECRET}})
        assert await ringer.ring("dev-12345678", "0123456789ab", "0123456789ab.a1b2c3")
        assert await ringer.notice("dev-12345678", "missed", "0123456789ab", collapse="0123456789ab")
        ring, notice = bodies
        assert ring == {
            "v": 1,
            "handle": "h1.k.A",
            "kind": "ring",
            "reason": "ring",
            "collapse": "0123456789ab",
            "data": {"t": "0123456789ab", "r": "0123456789ab.a1b2c3", "g": pairing_fingerprint(SECRET)},
        }
        assert notice["kind"] == "notice" and notice["reason"] == "missed"
        assert set(notice["data"]) == {"t", "g"}

    async def test_voip_ring_has_no_collapse(self, tmp_path):
        bodies = []

        def handler(req):
            bodies.append(json.loads(req.content))
            return _ok(req)

        ringer = self._ringer(tmp_path, handler)
        await ringer.ring("dev-12345678", "t1", "t1.aaaaaa")
        assert bodies[0]["handle"] == "h1.k.V" and "collapse" not in bodies[0]
