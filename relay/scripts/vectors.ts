// SPDX-License-Identifier: AGPL-3.0-only
// Builds testvectors/v1.json from fixed inputs by running the real relay code.
// `npm run vectors` rewrites the file; the test suite checks the file still matches.
//
// THE KEYS BELOW ARE PUBLIC TEST KEYS. NEVER USE THEM IN PRODUCTION.

import { b64std, b64url, fromB64url, hex, utf8 } from "../src/core/bytes.ts";
import { authorizationHeader, stringToSign, computeSignature } from "../src/core/auth.ts";
import { mapApnsResponse } from "../src/core/apns.ts";
import { parseConfig } from "../src/core/config.ts";
import { deriveKeys, hkdfBytes, HKDF_INFO, sha256 } from "../src/core/keys.ts";
import { handleAad, handlePlaintext, pairingFingerprint, sealHandle, secretBytes, type HandleData } from "../src/core/handle.ts";
import { createDeps, handle as relayHandle } from "../src/core/api.ts";

export const VECTOR_NOW = 1733390000;

function seq(start: number, n: number): Uint8Array {
  const b = new Uint8Array(n);
  for (let i = 0; i < n; i++) b[i] = (start + i) & 0xff;
  return b;
}

// Master keys: k1 = bytes 0x00..0x1f, k2 = bytes 0x20..0x3f.
export const TEST_MASTERS: Record<string, Uint8Array> = { k1: seq(0x00, 32), k2: seq(0x20, 32) };
export const TEST_RELAY_KEYS = `k2:${b64std(TEST_MASTERS.k2!)},k1:${b64std(TEST_MASTERS.k1!)}`;
export const TEST_CURRENT_KID = "k2";

const VOIP_TOKEN = "a0".repeat(8) + "b1".repeat(8) + "c2".repeat(8) + "d3".repeat(8);
const ALERT_TOKEN = "0f1e2d3c4b5a69788796a5b4c3d2e1f0".repeat(2);
const BUNDLE = "io.github.miunoo.ahoy";

interface HandleSpec {
  name: string;
  kid: string;
  nonce: Uint8Array;
  data: HandleData;
}

const HANDLE_SPECS: HandleSpec[] = [
  { name: "voip_production_k2", kid: "k2", nonce: seq(0xa0, 12), data: { token: VOIP_TOKEN, kind: "voip", env: "production", bundle: BUNDLE, iat: VECTOR_NOW } },
  { name: "alert_production_k2", kid: "k2", nonce: seq(0xb0, 12), data: { token: ALERT_TOKEN, kind: "alert", env: "production", bundle: BUNDLE, iat: VECTOR_NOW } },
  { name: "voip_sandbox_k1", kid: "k1", nonce: seq(0xc0, 12), data: { token: VOIP_TOKEN, kind: "voip", env: "sandbox", bundle: BUNDLE, iat: VECTOR_NOW - 86400 } },
  { name: "alert_sandbox_k1", kid: "k1", nonce: seq(0xd0, 12), data: { token: ALERT_TOKEN, kind: "alert", env: "sandbox", bundle: BUNDLE, iat: VECTOR_NOW - 86400 } },
];

const DESCRIPTION = {
  about: "Test vectors for the Ahoy! push relay protocol v1 (docs/2026-12-05-真推送设计.md §1.1, §1.2, §1.4). Produced by relay/scripts/vectors.ts from the real relay code; relay tests fail if this file drifts.",
  warning: "ALL KEYS IN THIS FILE ARE PUBLIC TEST KEYS. NEVER USE THEM IN PRODUCTION.",
  encodings: {
    b64url: "RFC 4648 §5 URL-safe alphabet, NO '=' padding. Decoders must reject padding, other alphabets and non-canonical trailing bits.",
    b64: "RFC 4648 §4 standard alphabet with padding. Used only in RELAY_KEYS configuration (the relay also accepts b64url there).",
    hex: "Lowercase hexadecimal.",
    strings: "Every string value is exact. JSON escapes (\\n, \\u4efb) belong to the JSON encoding, not to the value. Bodies are UTF-8.",
    unix: "Integer seconds since 1970-01-01T00:00:00Z.",
  },
  fields: {
    keys: "Per-kid master keys and the HKDF-derived subkeys. relay_env shows the same keys as relay configuration.",
    handles: "Sealed handles. Inputs: kid, nonce_hex, and the HandleData (token, kind, env, bundle, iat). Outputs: aad, plaintext (exact bytes encrypted), handle, secret (b64url), secret_hex, g.",
    bad_handles: "Handles the relay must refuse on /v1/push (validly signed with the secret the relay would derive for that handle string) with expect.status and expect.code.",
    signatures: "Request-signature vectors for POST /v1/push. Inputs: secret (b64url), ts (decimal string as sent), nonce (b64url of 16 bytes), body (exact request body). Outputs: body_sha256_hex, string_to_sign, sig (b64url), authorization (full header value).",
    payloads: "Snapshot of the APNs request the relay builds for each push kind x handle kind x reason at relay time `now`. request_body is the exact /v1/push body (signed with the handle's secret). expect.status is the relay's HTTP status; for 200, expect.apns gives host, path, headers (lowercase names, without the provider-token `authorization` header) and body (exact string sent to APNs). For errors, expect.code is the relay error code.",
    apns_mapping: "How the relay maps an APNs response (status, reason) to its own response (status, code, retry_after).",
  },
  algorithms: {
    hkdf: "HKDF-SHA256 (RFC 5869), salt = empty (zero-length), ikm = 32-byte master key, L = 32. info = utf8('s2a-seal-v1') -> seal_key, utf8('s2a-secret-v1') -> mac_key, utf8('s2a-ratelimit-v1') -> rl_key.",
    handle: "handle = 'h1.' + kid + '.' + b64url(nonce12 || AES-256-GCM-Encrypt(key=seal_key, iv=nonce12, plaintext=utf8(plaintext), aad=utf8('s2a-handle-v1|' + kid)) ) where the GCM output is ciphertext || 16-byte tag.",
    plaintext: "Compact JSON with keys in exactly this order: {\"t\":\"<token, lowercase hex>\",\"k\":\"v\"|\"a\",\"e\":\"s\"|\"p\",\"b\":\"<bundle id>\",\"i\":<iat>}. k: v = voip, a = alert. e: s = sandbox, p = production.",
    secret: "secret_bytes = HMAC-SHA256(key=mac_key[kid], msg=utf8(handle)); secret = b64url(secret_bytes) (43 characters).",
    g: "g = first 11 characters of b64url(HMAC-SHA256(key=secret_bytes, msg=utf8('s2a-ring-g'))). Pairing fingerprint carried in push data.g by the gateway and checked by the phone.",
    string_to_sign: "'s2a-push-v1' + '\\n' + ts + '\\n' + nonce + '\\n' + hex(SHA-256(raw body bytes)). ts and nonce are the exact header texts. Separators are single LF (0x0A) characters; no trailing newline.",
    sig: "sig = b64url(HMAC-SHA256(key=b64url_decode(secret), msg=utf8(string_to_sign))).",
    authorization: "Header value: 'S2A1 ts=' + ts + ', nonce=' + nonce + ', sig=' + sig. ts is 1-12 decimal digits; nonce is 22 b64url characters (16 random bytes, fresh per request); sig is 43 b64url characters. The relay accepts ts within +-120 s of its clock.",
  },
};

async function buildHandles() {
  const out = [];
  for (const s of HANDLE_SPECS) {
    const keys = await deriveKeys(s.kid, TEST_MASTERS[s.kid]!);
    const handle = await sealHandle(keys, s.data, s.nonce);
    const sb = await secretBytes(keys, handle);
    out.push({
      name: s.name,
      kid: s.kid,
      token: s.data.token,
      kind: s.data.kind,
      env: s.data.env,
      bundle: s.data.bundle,
      iat: s.data.iat,
      nonce_hex: hex(s.nonce),
      aad: handleAad(s.kid),
      plaintext: handlePlaintext(s.data),
      handle,
      secret: b64url(sb),
      secret_hex: hex(sb),
      g: await pairingFingerprint(sb),
    });
  }
  return out;
}

type HandleVec = Awaited<ReturnType<typeof buildHandles>>[number];

function tamper(handle: string): string {
  // Flip one character in the middle of the sealed blob (still valid b64url).
  const i = handle.length - 30;
  const c = handle[i] === "A" ? "B" : "A";
  return handle.slice(0, i) + c + handle.slice(i + 1);
}

async function buildBadHandles(handles: HandleVec[]) {
  const v = handles[0]!;
  const k1 = await deriveKeys("k1", TEST_MASTERS.k1!);
  // Sealed with k1's key but labelled k2: the aad (and the key) no longer match.
  const relabelled = (await sealHandle(k1, HANDLE_SPECS[0]!.data, seq(0xe0, 12))).replace(/^h1\.k1\./, "h1.k2.");
  const k9 = await deriveKeys("k9", seq(0x40, 32));
  return [
    { name: "tampered_blob", handle: tamper(v.handle), expect: { status: 401, code: "handle_invalid" } },
    { name: "wrong_prefix", handle: v.handle.replace(/^h1\./, "h2."), expect: { status: 401, code: "handle_invalid" } },
    { name: "relabelled_kid", handle: relabelled, expect: { status: 401, code: "handle_invalid" } },
    { name: "retired_kid", handle: await sealHandle(k9, HANDLE_SPECS[0]!.data, seq(0xf0, 12)), expect: { status: 401, code: "handle_expired" } },
  ];
}

function pushBody(handle: string, kind: string, extra: Record<string, unknown>): string {
  return JSON.stringify({ v: 1, handle, kind, ...extra });
}

async function buildSignatures(handles: HandleVec[]) {
  const cases = [
    { name: "ring_ascii", h: handles[0]!, ts: VECTOR_NOW, nonce: seq(0x10, 16), body: pushBody(handles[0]!.handle, "ring", { ttl: 30, data: { t: "task-42", r: "task-42.a1b2c3", g: handles[0]!.g } }) },
    { name: "notice_utf8", h: handles[1]!, ts: VECTOR_NOW + 5, nonce: seq(0x30, 16), body: pushBody(handles[1]!.handle, "notice", { reason: "done", collapse: "task-7", data: { t: "任务-7", n: 3 } }) },
  ];
  const out = [];
  for (const c of cases) {
    const secret = fromB64url(c.h.secret)!;
    const body = utf8(c.body);
    const nonce = b64url(c.nonce);
    out.push({
      name: c.name,
      handle_ref: c.h.name,
      secret: c.h.secret,
      ts: String(c.ts),
      nonce,
      body: c.body,
      body_sha256_hex: hex(await sha256(body)),
      string_to_sign: await stringToSign(String(c.ts), nonce, body),
      sig: b64url(await computeSignature(secret, String(c.ts), nonce, body)),
      authorization: await authorizationHeader(secret, c.ts, c.nonce, body),
    });
  }
  return out;
}

async function buildPayloads(handles: HandleVec[]) {
  const byName = new Map(handles.map((h) => [h.name, h]));
  const ring = { t: "task-42", r: "task-42.a1b2c3" };
  const cases: { name: string; h: string; body: Record<string, unknown> }[] = [
    { name: "ring_voip_production", h: "voip_production_k2", body: { kind: "ring", data: { ...ring, g: byName.get("voip_production_k2")!.g } } },
    { name: "ring_voip_sandbox_ttl45_collapse_ignored", h: "voip_sandbox_k1", body: { kind: "ring", reason: "ring", ttl: 45, collapse: "task-42", data: { ...ring, g: byName.get("voip_sandbox_k1")!.g } } },
    { name: "ring_alert_production", h: "alert_production_k2", body: { kind: "ring", collapse: "task-42", data: { ...ring, g: byName.get("alert_production_k2")!.g } } },
    { name: "ring_alert_sandbox_no_data", h: "alert_sandbox_k1", body: { kind: "ring" } },
    { name: "notice_done", h: "alert_production_k2", body: { kind: "notice", reason: "done", collapse: "task-42", data: { t: "task-42" } } },
    { name: "notice_waiting", h: "alert_production_k2", body: { kind: "notice", reason: "waiting", data: { t: "task-42" } } },
    { name: "notice_missed", h: "alert_production_k2", body: { kind: "notice", reason: "missed", collapse: "task-42", ttl: 3600, data: { t: "task-42" } } },
    { name: "notice_test", h: "alert_sandbox_k1", body: { kind: "notice", reason: "test" } },
    { name: "notice_to_voip_refused", h: "voip_production_k2", body: { kind: "notice", reason: "done", data: { t: "task-42" } } },
  ];
  const config = parseConfig({ RELAY_APNS: "fake", RELAY_KEYS: TEST_RELAY_KEYS, RELAY_CURRENT_KID: TEST_CURRENT_KID, RELAY_LOG: "off" });
  const deps = await createDeps(config, { now: () => VECTOR_NOW });
  const out = [];
  let n = 0;
  for (const c of cases) {
    const h = byName.get(c.h)!;
    const body = JSON.stringify({ v: 1, handle: h.handle, ...c.body });
    const bytes = utf8(body);
    const authz = await authorizationHeader(fromB64url(h.secret)!, VECTOR_NOW, seq(0x80 + n++, 16), bytes);
    const before = deps.fake!.pushes.length;
    const res = await relayHandle(
      { method: "POST", path: "/v1/push", headers: { "content-type": "application/json", authorization: authz }, body: bytes, ip: "192.0.2.1" },
      deps,
    );
    let expect: Record<string, unknown>;
    if (res.status === 200) {
      const p = deps.fake!.pushes[before]!;
      expect = { status: 200, apns: { host: p.host, path: "/3/device/" + p.token, headers: p.headers, body: p.raw } };
    } else {
      expect = { status: res.status, code: (JSON.parse(res.body) as { error: { code: string } }).error.code };
    }
    out.push({ name: c.name, handle_ref: c.h, now: VECTOR_NOW, request_body: body, expect });
  }
  return out;
}

function buildMapping() {
  const rows: [number, string | null][] = [
    [200, null],
    [410, "Unregistered"],
    [400, "BadDeviceToken"],
    [400, "DeviceTokenNotForTopic"],
    [400, "BadCollapseId"],
    [403, "InvalidProviderToken"],
    [403, "ExpiredProviderToken"],
    [429, "TooManyRequests"],
    [429, "TooManyProviderTokenUpdates"],
    [500, "InternalServerError"],
    [503, "ServiceUnavailable"],
    [413, "PayloadTooLarge"],
  ];
  const out: Record<string, unknown>[] = rows.map(([s, r]) => {
    const m = mapApnsResponse(s, r ?? undefined);
    const row: Record<string, unknown> = { apns_status: s, apns_reason: r, relay_status: m.status, relay_code: m.code };
    if (m.retryAfter !== undefined) row.retry_after = m.retryAfter;
    if (m.scope !== undefined) row.scope = m.scope;
    return row;
  });
  out.push({ apns_status: null, apns_reason: "network error or timeout (5 s)", relay_status: 504, relay_code: "apns_timeout" });
  out[6]!.note = "The relay first refreshes its provider token and retries once; this row is the result if the retry fails the same way.";
  return out;
}

export async function buildVectors(): Promise<unknown> {
  const keys = [];
  for (const kid of ["k1", "k2"]) {
    const m = TEST_MASTERS[kid]!;
    keys.push({
      kid,
      master_hex: hex(m),
      master_b64: b64std(m),
      seal_key_hex: hex(await hkdfBytes(m, HKDF_INFO.seal)),
      mac_key_hex: hex(await hkdfBytes(m, HKDF_INFO.secret)),
      rl_key_hex: hex(await hkdfBytes(m, HKDF_INFO.ratelimit)),
    });
  }
  const handles = await buildHandles();
  return {
    format: "ahoy-relay-testvectors",
    version: 1,
    ...DESCRIPTION,
    relay_env: { RELAY_KEYS: TEST_RELAY_KEYS, RELAY_CURRENT_KID: TEST_CURRENT_KID, RELAY_BUNDLE_IDS: BUNDLE, RELAY_ENVS: "sandbox,production" },
    keys,
    handles,
    bad_handles: await buildBadHandles(handles),
    signatures: await buildSignatures(handles),
    payloads: await buildPayloads(handles),
    apns_mapping: buildMapping(),
  };
}

export async function renderVectors(): Promise<string> {
  return JSON.stringify(await buildVectors(), null, 2) + "\n";
}
