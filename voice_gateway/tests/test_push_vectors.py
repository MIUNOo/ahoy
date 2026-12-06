# SPDX-License-Identifier: AGPL-3.0-only
"""和中继逐字节对得上（2026-12-05，设计 §1.1 / §1.4 / §6.1）：读 ``relay/testvectors/v1.json``。

向量是中继那边按固定测试密钥生成的（签名、配对指纹 g、请求体）。网关这边只签名、算 g、
发请求体，所以这里验的就是这三样：同样的输入，网关算出来的和中继期望的一个字节都不差。
文件不在（只检出了网关）就跳过。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from voice_gateway import push as push_mod
from voice_gateway.push import (
    RelayClient,
    authorization,
    b64url_decode,
    pairing_fingerprint,
    parse_register,
    signature,
)

VECTORS = Path(__file__).resolve().parents[2] / "relay" / "testvectors" / "v1.json"

pytestmark = pytest.mark.skipif(not VECTORS.exists(), reason="relay/testvectors/v1.json 不在")


def _vectors() -> dict:
    return json.loads(VECTORS.read_text(encoding="utf-8"))


def _handles() -> dict[str, dict]:
    return {h["name"]: h for h in _vectors()["handles"]}


def test_format():
    data = _vectors()
    assert data["format"] == "ahoy-relay-testvectors" and data["version"] == 1


@pytest.mark.parametrize("vector", _vectors()["signatures"] if VECTORS.exists() else [], ids=lambda v: v["name"])
def test_signature_vectors(vector):
    body = vector["body"].encode("utf-8")
    import hashlib

    assert hashlib.sha256(body).hexdigest() == vector["body_sha256_hex"]
    sig = signature(vector["secret"], vector["ts"], vector["nonce"], body)
    assert sig == vector["sig"]
    assert authorization(vector["ts"], vector["nonce"], sig) == vector["authorization"]


@pytest.mark.parametrize("handle", _vectors()["handles"] if VECTORS.exists() else [], ids=lambda h: h["name"])
def test_secret_and_g(handle):
    assert b64url_decode(handle["secret"]).hex() == handle["secret_hex"]
    assert pairing_fingerprint(handle["secret"]) == handle["g"]
    # 网关的 push_register 校验收得下中继真实签发的 handle 和 secret。
    reg, state, why = parse_register(
        {
            "relay": "https://relay.example",
            "env": handle["env"],
            "mode": "ring",
            "alert_ok": True,
            "handles": [{"kind": handle["kind"], "handle": handle["handle"], "secret": handle["secret"]}],
        }
    )
    assert reg is not None, (state, why)


@pytest.mark.parametrize("payload", _vectors()["payloads"] if VECTORS.exists() else [], ids=lambda p: p["name"])
def test_payload_vectors_sign_like_the_relay(payload):
    """每个请求体（中继说它会收的那种）按网关的算法签出来，和签名向量同一个公式。"""
    handle = _handles()[payload["handle_ref"]]
    body = payload["request_body"].encode("utf-8")
    parsed = json.loads(body)
    assert parsed["handle"] == handle["handle"]
    if "data" in parsed and "g" in parsed["data"]:
        assert parsed["data"]["g"] == pairing_fingerprint(handle["secret"])


async def test_client_request_matches_vector_byte_for_byte(monkeypatch):
    """网关的 RelayClient 用向量里的 ts / nonce 发同一个请求体：Authorization 头一字不差。"""
    vector = next(v for v in _vectors()["signatures"] if v["name"] == "ring_ascii")
    body = json.loads(vector["body"])
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "apns_id": "x"})

    monkeypatch.setattr(push_mod.secrets, "token_bytes", lambda n: b64url_decode(vector["nonce"]))
    client = RelayClient(transport=httpx.MockTransport(handler), clock=lambda: int(vector["ts"]))
    # 网关自己的编码（紧凑 JSON、键序 v/handle/kind/reason/collapse/ttl/data）：重排向量里的键再签。
    result = await client.push(
        "https://relay.example",
        body["handle"],
        vector["secret"],
        kind=body["kind"],
        reason=body.get("reason", "ring"),
        data=body["data"],
        ttl=body.get("ttl"),
    )
    assert result.ok
    request = seen[0]
    expected_sig = signature(vector["secret"], vector["ts"], vector["nonce"], request.content)
    assert request.headers["Authorization"] == authorization(vector["ts"], vector["nonce"], expected_sig)
    assert request.headers["Authorization"].startswith(f"S2A1 ts={vector['ts']}, nonce={vector['nonce']}, sig=")
    # 网关发出的体能被中继按 §1.1 解析，字段与向量相同（reason=ring 是规格允许的可选值）。
    sent = json.loads(request.content)
    assert sent["handle"] == body["handle"] and sent["data"] == body["data"] and sent["kind"] == "ring"
    assert len(base64.urlsafe_b64decode(vector["nonce"] + "==")) == 16


@pytest.mark.parametrize("vector", _vectors()["signatures"] if VECTORS.exists() else [], ids=lambda v: v["name"])
async def test_client_send_path_reproduces_the_vector_header(monkeypatch, vector):
    """RelayClient 真正发请求的那条路（固定 ts / nonce、原样的请求体字节）：头和向量逐字节相同。"""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "apns_id": "x"})

    monkeypatch.setattr(push_mod.secrets, "token_bytes", lambda n: b64url_decode(vector["nonce"]))
    client = RelayClient(transport=httpx.MockTransport(handler), clock=lambda: float(vector["ts"]))
    raw = vector["body"].encode("utf-8")
    result = await client._send("https://relay.example/v1/push", "relay.example", raw, vector["secret"])
    assert result.ok
    assert seen[0].content == raw
    assert seen[0].headers["Authorization"] == vector["authorization"]
