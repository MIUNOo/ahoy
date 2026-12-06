// SPDX-License-Identifier: AGPL-3.0-only
// The pure HTTP handler: routing, validation, auth, rate limits, APNs error paths, logging.
import { test } from "node:test";
import assert from "node:assert/strict";
import { handle, denyHash, BODY_MAX } from "../src/core/api.ts";
import { utf8 } from "../src/core/bytes.ts";
import { TransportError, type ApnsTransport, type TransportRequest } from "../src/core/apns.ts";
import { get, json, makeRelay, newToken, post, push, register, T0 } from "./helpers.ts";

const RING = { kind: "ring", data: { t: "task-1", r: "task-1.abc" } };

test("info, 404, 405, common headers", async () => {
  const r = await makeRelay();
  const info = await get(r, "/v1/info");
  assert.equal(info.status, 200);
  assert.equal(info.headers["s2a-relay"], "1");
  const j = json(info);
  assert.deepEqual(j.bundles, ["io.github.miunoo.ahoy"]);
  assert.deepEqual(j.kinds, ["voip", "alert"]);
  assert.equal(j.limits.body_max, 2048);
  const nf = await get(r, "/nope");
  assert.equal(nf.status, 404);
  assert.deepEqual(json(nf), { error: { code: "not_found" } });
  assert.equal(nf.headers["s2a-relay"], "1");
  const m = await get(r, "/v1/push");
  assert.equal(m.status, 405);
  assert.equal(m.headers.allow, "POST");
  assert.equal((await get(r, "/v1/probe")).status, 404, "probe off by default");
});

test("register: success and errors", async () => {
  const r = await makeRelay({ RELAY_ENVS: "production" });
  const token = newToken().toUpperCase();
  const ok = await post(r, "/v1/register", { v: 1, token, kind: "voip", env: "production", bundle: "io.github.miunoo.ahoy", attest: null });
  assert.equal(ok.status, 200);
  const j = json(ok);
  assert.match(j.handle, /^h1\.k2\.[A-Za-z0-9_-]+$/);
  assert.equal(j.secret.length, 43);
  assert.deepEqual([j.kind, j.env, j.kid, j.iat, j.reregister_after], ["voip", "production", "k2", T0, 30 * 86400]);
  const opened = await (await import("../src/core/handle.ts")).unsealHandle(r.deps.ring, j.handle);
  assert.ok(opened.ok && opened.data.token === token.toLowerCase(), "token stored lowercase");

  const base = { v: 1, token: newToken(), kind: "alert", env: "production", bundle: "io.github.miunoo.ahoy" };
  const cases: [Record<string, unknown>, number, string][] = [
    [{ ...base, v: 2 }, 400, "bad_request"],
    [{ ...base, token: "abc" }, 400, "bad_request"],
    [{ ...base, token: "a".repeat(63) }, 400, "bad_request"],
    [{ ...base, token: "ab".repeat(101) }, 400, "bad_request"],
    [{ ...base, token: "zz".repeat(32) }, 400, "bad_request"],
    [{ ...base, kind: "silent" }, 400, "bad_request"],
    [{ ...base, env: "staging" }, 400, "bad_request"],
    [{ ...base, extra: 1 }, 400, "bad_request"],
    [{ ...base, attest: 5 }, 400, "bad_request"],
    [{ ...base, bundle: "com.example.other" }, 400, "bundle_not_allowed"],
    [{ ...base, env: "sandbox" }, 400, "env_not_allowed"],
  ];
  for (const [body, status, code] of cases) {
    const res = await post(r, "/v1/register", body);
    assert.equal(res.status, status, JSON.stringify(body));
    assert.deepEqual(json(res), { error: { code } });
  }
  assert.equal((await post(r, "/v1/register", "[1]")).status, 400);
  assert.equal((await post(r, "/v1/register", "{not json")).status, 400);
  const ct = await handle({ method: "POST", path: "/v1/register", headers: { "content-type": "text/plain" }, body: utf8(JSON.stringify(base)), ip: "x" }, r.deps);
  assert.equal(ct.status, 415);
  const big = await post(r, "/v1/register", { ...base, attest: "x".repeat(BODY_MAX) });
  assert.equal(big.status, 413);
  assert.deepEqual(json(big), { error: { code: "payload_too_large" } });
});

test("push: happy path for both handle kinds", async () => {
  const r = await makeRelay();
  const v = await register(r, "voip");
  const res = await push(r, v, RING);
  assert.equal(res.status, 200);
  assert.equal(json(res).ok, true);
  assert.match(json(res).apns_id, /^[0-9A-F-]{36}$/);
  const a = await register(r, "alert");
  assert.equal((await push(r, a, { kind: "notice", reason: "waiting", ttl: 3600, collapse: "task.1_x-y" })).status, 200);
  assert.equal((await push(r, a, { kind: "ring", reason: "ring", reason2: undefined })).status, 200);
  assert.equal((await push(r, a, { kind: "notice", reason: "done", collapse: null, ttl: null, data: null })).status, 200, "null = absent");
  assert.equal(r.deps.fake!.pushes.length, 4);
});

test("push: body validation", async () => {
  const r = await makeRelay();
  const v = await register(r, "voip");
  const a = await register(r, "alert");
  const cases: [any, Record<string, unknown>, string][] = [
    [v, { kind: "ring", v: 2 }, "bad_request"],
    [v, { kind: "boom" }, "bad_request"],
    [v, { kind: "ring", reason: "done" }, "bad_request"],
    [a, { kind: "notice" }, "bad_request"],
    [a, { kind: "notice", reason: "ring" }, "bad_request"],
    [a, { kind: "notice", reason: "toString" }, "bad_request"],
    [v, { kind: "ring", ttl: 61 }, "bad_request"],
    [v, { kind: "ring", ttl: 0 }, "bad_request"],
    [v, { kind: "ring", ttl: 1.5 }, "bad_request"],
    [a, { kind: "notice", reason: "done", ttl: 3601 }, "bad_request"],
    [a, { kind: "notice", reason: "done", collapse: "x".repeat(65) }, "bad_request"],
    [a, { kind: "notice", reason: "done", collapse: "a b" }, "bad_request"],
    [v, { kind: "ring", unknown: true }, "bad_request"],
    [v, { kind: "ring", data: [] }, "bad_data"],
    [v, { kind: "ring", data: "x" }, "bad_data"],
    [v, { kind: "ring", data: { a: 1, b: 2, c: 3, d: 4, e: 5, f: 6, g: 7 } }, "bad_data"],
    [v, { kind: "ring", data: { Upper: "x" } }, "bad_data"],
    [v, { kind: "ring", data: { toolongkey: "x" } }, "bad_data"],
    [v, { kind: "ring", data: { t: { nested: 1 } } }, "bad_data"],
    [v, { kind: "ring", data: { t: true } }, "bad_data"],
    [v, { kind: "ring", data: { t: "x".repeat(250) } }, "bad_data"],
  ];
  for (const [reg, fields, code] of cases) {
    const res = await push(r, reg, fields);
    assert.equal(res.status, 400, JSON.stringify(fields));
    assert.equal(json(res).error.code, code, JSON.stringify(fields));
  }
  assert.equal(r.deps.fake!.pushes.length, 0);
  const ok = await push(r, v, { kind: "ring", data: { t: "x".repeat(200), n: 1.5 } });
  assert.equal(ok.status, 200);
});

test("push: signature, skew, replay", async () => {
  const r = await makeRelay();
  const v = await register(r, "voip");
  const other = await register(r, "voip");
  // Wrong secret (another handle's).
  let res = await push(r, v, RING, { secret: other.secret });
  assert.equal(res.status, 401);
  assert.equal(json(res).error.code, "bad_signature");
  // Missing / malformed header.
  res = await post(r, "/v1/push", { v: 1, handle: v.handle, kind: "ring" });
  assert.equal(json(res).error.code, "bad_signature");
  // Body altered after signing: sign one body, send another.
  const body = JSON.stringify({ v: 1, handle: v.handle, kind: "ring" });
  const { authorizationHeader } = await import("../src/core/auth.ts");
  const { fromB64url } = await import("../src/core/bytes.ts");
  const auth = await authorizationHeader(fromB64url(v.secret)!, T0, new Uint8Array(16).fill(9), utf8(body));
  res = await post(r, "/v1/push", body + " ", { authorization: auth });
  assert.equal(json(res).error.code, "bad_signature", "one extra byte breaks the signature");
  res = await post(r, "/v1/push", body, { authorization: auth.replace(/nonce=[^,]+/, "nonce=CQkJCQkJCQkJCQkJCQkJCA") });
  assert.equal(json(res).error.code, "bad_signature", "nonce is covered by the signature");
  res = await post(r, "/v1/push", body, { authorization: auth });
  assert.equal(res.status, 200, "identical bytes verify");
  // Replay of the exact request.
  res = await post(r, "/v1/push", body, { authorization: auth });
  assert.equal(res.status, 409);
  assert.equal(json(res).error.code, "replayed");
  // Clock skew.
  res = await push(r, v, RING, { ts: T0 - 121 });
  assert.equal(res.status, 401);
  assert.deepEqual(json(res), { error: { code: "clock_skew", server_time: T0 } });
  assert.equal((await push(r, v, RING, { ts: T0 + 120 })).status, 200);
});

test("push: handle lifecycle (age, retired bundle/env, deny list)", async () => {
  const r = await makeRelay({ RELAY_MAX_HANDLE_AGE_DAYS: "10" });
  const v = await register(r, "voip");
  r.clock.now = T0 + 10 * 86400;
  assert.equal((await push(r, v, RING)).status, 200);
  r.clock.now = T0 + 10 * 86400 + 1;
  const res = await push(r, v, RING);
  assert.equal(res.status, 401);
  assert.equal(json(res).error.code, "handle_expired");

  // A handle for a bundle the relay no longer serves.
  const r2 = await makeRelay({ RELAY_BUNDLE_IDS: "io.github.miunoo.ahoy,com.example.selfbuild" });
  const tok = newToken();
  const reg = json(await post(r2, "/v1/register", { v: 1, token: tok, kind: "voip", env: "production", bundle: "com.example.selfbuild" }));
  const r3 = await makeRelay({ RELAY_ENVS: "sandbox" });
  const res3 = await push(r3, reg, RING);
  assert.equal(json(res3).error.code, "handle_expired");

  // Deny list.
  const r4 = await makeRelay({ RELAY_DENY: (await denyHash(tok)).slice(0, 20) });
  assert.equal(json(await push(r4, reg, RING)).error.code, "handle_expired", "bundle check first");
  const r5 = await makeRelay({ RELAY_DENY: (await denyHash(tok)).slice(0, 20), RELAY_BUNDLE_IDS: "com.example.selfbuild" });
  const denied = await push(r5, reg, RING);
  assert.equal(denied.status, 410);
  assert.equal(json(denied).error.code, "unregistered");
  const reReg = await post(r5, "/v1/register", { v: 1, token: tok, kind: "voip", env: "production", bundle: "com.example.selfbuild" });
  assert.equal(reReg.status, 400);
});

test("push: wrong kind", async () => {
  const r = await makeRelay();
  const v = await register(r, "voip");
  const res = await push(r, v, { kind: "notice", reason: "missed" });
  assert.equal(res.status, 409);
  assert.equal(json(res).error.code, "wrong_kind");
});

test("rate limits: per token (ring, notice, daily), per IP push and register", async () => {
  const r = await makeRelay({ RELAY_RATE_TOKEN_PER_DAY: "20" });
  const token = newToken();
  const v1 = await register(r, "voip", token);
  const v2 = await register(r, "voip", token);
  // Six rings per 10 minutes per token, counted across handles of the same token.
  for (let i = 0; i < 6; i++) assert.equal((await push(r, i % 2 ? v1 : v2, RING)).status, 200);
  const limited = await push(r, v1, RING);
  assert.equal(limited.status, 429);
  const e = json(limited).error;
  assert.equal(e.code, "rate_limited");
  assert.equal(e.scope, "token");
  assert.ok(e.retry_after > 0 && e.retry_after <= 600);
  assert.equal(limited.headers["retry-after"], String(e.retry_after));
  // Notices to an alert handle of the same token have their own 10-minute budget.
  const a = await register(r, "alert", token);
  for (let i = 0; i < 12; i++) assert.equal((await push(r, a, { kind: "notice", reason: "done" })).status, 200, `notice ${i}`);
  assert.equal((await push(r, a, { kind: "notice", reason: "done" })).status, 429);
  // Daily total (limit 20 here): 6 + 1 + 12 + 1 attempts = 20 counted so far.
  r.clock.now += 600;
  assert.equal((await push(r, v1, RING)).status, 429, "daily budget used up");

  const r2 = await makeRelay({ RELAY_RATE_IP_PUSH_PER_10MIN: "3", RELAY_RATE_IP_REGISTER_PER_HOUR: "2" });
  const x = await register(r2, "voip");
  await register(r2, "voip");
  const reg3 = await post(r2, "/v1/register", { v: 1, token: newToken(), kind: "voip", env: "production", bundle: "io.github.miunoo.ahoy" });
  assert.equal(reg3.status, 429);
  assert.equal(json(reg3).error.scope, "ip");
  for (let i = 0; i < 3; i++) await push(r2, x, RING, { ip: "203.0.113.9" });
  const ipLimited = await push(r2, x, RING, { ip: "203.0.113.9" });
  assert.equal(json(ipLimited).error.scope, "ip");
  assert.equal((await push(r2, x, RING, { ip: "203.0.113.10" })).status, 200, "other IP unaffected");
});

class ScriptedTransport implements ApnsTransport {
  calls: TransportRequest[] = [];
  answers: (() => Promise<{ status: number; reason?: string; apnsId?: string }>)[] = [];
  async send(req: TransportRequest) {
    this.calls.push(req);
    const next = this.answers.shift();
    if (!next) return { status: 200, apnsId: "id-1" };
    return next();
  }
}

async function liveRelay(t: ScriptedTransport) {
  const pair = (await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"])) as CryptoKeyPair;
  const der = Buffer.from(await crypto.subtle.exportKey("pkcs8", pair.privateKey)).toString("base64");
  return makeRelay(
    { RELAY_APNS: "live", APNS_TEAM_ID: "TEAMID1234", APNS_KEY_ID: "KEYID12345", APNS_PRIVATE_KEY: `-----BEGIN PRIVATE KEY-----\n${der}\n-----END PRIVATE KEY-----` },
    { transport: t },
  );
}

test("live mode: request shape, ExpiredProviderToken retry, error mapping", async () => {
  const t = new ScriptedTransport();
  const r = await liveRelay(t);
  assert.equal(r.deps.fake, null);
  assert.equal((await post(r, "/_fake/reset", {})).status, 404, "no debug routes in live mode");
  const v = await register(r, "voip");
  let res = await push(r, v, RING);
  assert.equal(res.status, 200);
  assert.equal(json(res).apns_id, "id-1");
  const call = t.calls[0]!;
  assert.match(call.headers.authorization!, /^bearer [\w-]+\.[\w-]+\.[\w-]+$/);
  assert.equal(call.timeoutMs, 5000);

  // ExpiredProviderToken → new token, one retry.
  t.answers.push(async () => ({ status: 403, reason: "ExpiredProviderToken" }));
  res = await push(r, v, RING);
  assert.equal(res.status, 200);
  assert.notEqual(t.calls[2]!.headers.authorization, t.calls[1]!.headers.authorization);
  // Twice expired → 502, only one retry.
  t.answers.push(async () => ({ status: 403, reason: "ExpiredProviderToken" }), async () => ({ status: 403, reason: "ExpiredProviderToken" }));
  const before = t.calls.length;
  res = await push(r, v, RING);
  assert.equal(res.status, 502);
  assert.equal(t.calls.length - before, 2);
  // InvalidProviderToken → 502, no retry.
  t.answers.push(async () => ({ status: 403, reason: "InvalidProviderToken" }));
  const b2 = t.calls.length;
  res = await push(r, v, RING);
  assert.deepEqual(json(res), { error: { code: "relay_misconfigured" } });
  assert.equal(t.calls.length - b2, 1);

  const rows: [() => Promise<any>, number, string, number?][] = [
    [async () => ({ status: 410, reason: "Unregistered" }), 410, "unregistered"],
    [async () => ({ status: 400, reason: "BadDeviceToken" }), 410, "bad_token"],
    [async () => ({ status: 400, reason: "DeviceTokenNotForTopic" }), 410, "token_not_for_topic"],
    [async () => ({ status: 400, reason: "BadExpirationDate" }), 500, "relay_bug"],
    [async () => ({ status: 429, reason: "TooManyRequests" }), 429, "rate_limited", 60],
    [async () => ({ status: 503, reason: "ServiceUnavailable" }), 503, "apns_unavailable", 30],
    [async () => { throw new TransportError("timeout", true); }, 504, "apns_timeout"],
    [async () => { throw new Error("boom"); }, 504, "apns_timeout"],
  ];
  for (const [answer, status, code, retry] of rows) {
    const reg = await register(r, "voip");
    t.answers.push(answer);
    res = await push(r, reg, RING);
    assert.equal(res.status, status, code);
    assert.equal(json(res).error.code, code);
    if (retry !== undefined) assert.equal(res.headers["retry-after"], String(retry));
  }
});

test("logs never contain tokens, handles, secrets, data or IPs", async () => {
  const t = new ScriptedTransport();
  const r = await liveRelay(t);
  const ip = "203.0.113.77";
  const v = await register(r, "voip");
  t.answers.push(async () => ({ status: 410, reason: "Unregistered" }));
  await push(r, v, { kind: "ring", data: { t: "secret-task-title" } }, { ip });
  await push(r, v, RING, { ip, secret: (await register(r)).secret });
  await post(r, "/v1/register", { v: 1, token: "zz", kind: "voip" });
  const text = JSON.stringify(r.logs);
  for (const s of [v.token, v.handle, v.secret, "secret-task-title", ip, v.handle.slice(6, 30)]) assert.ok(!text.includes(s), s);
  assert.ok(r.logs.some((l) => l.route === "/v1/push" && l.status === 410 && l.apns_status === 410 && l.apns_reason === "Unregistered" && l.handle_kind === "voip"));
  const allowed = new Set(["method", "route", "status", "code", "kind", "handle_kind", "env", "apns_status", "apns_reason", "ms"]);
  for (const l of r.logs) for (const k of Object.keys(l)) assert.ok(allowed.has(k), k);
});

test("probe route only when RELAY_PROBE=on", async () => {
  const r = await makeRelay({ RELAY_PROBE: "on" });
  const res = await get(r, "/v1/probe");
  assert.equal(res.status, 200);
  const j = json(res);
  assert.equal(j.results.length, 2);
  assert.deepEqual(j.results.map((x: any) => x.host), ["api.sandbox.push.apple.com", "api.push.apple.com"]);
});

test("fake debug routes: script and reset", async () => {
  const r = await makeRelay();
  const v = await register(r, "voip");
  assert.equal((await post(r, "/_fake/script", { token: v.token, status: 400, reason: "BadDeviceToken", times: 1 })).status, 200);
  assert.equal(json(await push(r, v, RING)).error.code, "bad_token");
  assert.equal((await push(r, v, RING)).status, 200, "rule used up");
  assert.equal((await post(r, "/_fake/script", { token: "*", status: 99 })).status, 400);
  assert.equal(json(await get(r, "/_fake/pushes")).pushes.length, 2);
  await post(r, "/_fake/reset", {});
  assert.equal(json(await get(r, "/_fake/pushes")).pushes.length, 0);
});
