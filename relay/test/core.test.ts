// SPDX-License-Identifier: AGPL-3.0-only
// Unit tests for the pure core modules: bytes, handles, auth, payloads, JWT, limiter, config.
import { test } from "node:test";
import assert from "node:assert/strict";
import { b64url, ctEqual, fromB64any, fromB64url, utf8 } from "../src/core/bytes.ts";
import { authorizationHeader, parseAuthorization, withinSkew } from "../src/core/auth.ts";
import { CachedJwt, JWT_REFRESH_SECONDS, importP8, mapApnsResponse, signJwt } from "../src/core/apns.ts";
import { ConfigError, parseConfig } from "../src/core/config.ts";
import { parseHandle, sealHandle, unsealHandle, type HandleData } from "../src/core/handle.ts";
import { buildKeyRing, deriveKeys } from "../src/core/keys.ts";
import { buildApnsRequest, NOTICE_TEMPLATES, type NoticeReason } from "../src/core/payload.ts";
import { MemoryRateLimiter, NonceCache } from "../src/core/ratelimit.ts";
import { T0 } from "./helpers.ts";

const master = (b: number) => new Uint8Array(32).fill(b);
const DATA: HandleData = { token: "ab".repeat(32), kind: "voip", env: "production", bundle: "io.github.miunoo.ahoy", iat: T0 };

test("b64url is unpadded and strict", () => {
  assert.equal(b64url(new Uint8Array([0xfb, 0xff])), "-_8");
  assert.deepEqual(fromB64url("-_8"), new Uint8Array([0xfb, 0xff]));
  assert.equal(fromB64url("-_8="), null, "padding refused");
  assert.equal(fromB64url("+/8"), null, "standard alphabet refused");
  assert.equal(fromB64url("-_9"), null, "non-canonical trailing bits refused");
  assert.equal(fromB64url("A"), null);
  assert.deepEqual(fromB64any("+/8="), new Uint8Array([0xfb, 0xff]));
});

test("ctEqual", () => {
  assert.ok(ctEqual(new Uint8Array([1, 2]), new Uint8Array([1, 2])));
  assert.ok(!ctEqual(new Uint8Array([1, 2]), new Uint8Array([1, 3])));
  assert.ok(!ctEqual(new Uint8Array([1]), new Uint8Array([1, 0])));
});

test("handle round trip, tamper, wrong kid, retired kid", async () => {
  const ring = await buildKeyRing(new Map([["k1", master(1)], ["k2", master(2)]]), "k2");
  const h = await sealHandle(ring.current, DATA, new Uint8Array(12));
  assert.ok(h.startsWith("h1.k2."));
  assert.ok(h.length < 260, `handle length ${h.length}`);
  const ok = await unsealHandle(ring, h);
  assert.ok(ok.ok && ok.data.token === DATA.token && ok.data.kind === "voip");

  const blob = h.slice(6);
  const t =h.slice(0, 20) + (h[20] === "A" ? "B" : "A") + h.slice(21);
  assert.deepEqual(await unsealHandle(ring, t), { ok: false, code: "handle_invalid" });

  // Same blob under the other kid's label: wrong key and wrong aad.
  assert.deepEqual(await unsealHandle(ring, h.replace("h1.k2.", "h1.k1.")), { ok: false, code: "handle_invalid" });

  // Issued under a kid that has since been removed.
  const old = await sealHandle(await deriveKeys("k0", master(9)), DATA, new Uint8Array(12));
  assert.deepEqual(await unsealHandle(ring, old), { ok: false, code: "handle_expired" });

  for (const bad of ["", "h1.", "h1.k2", "h1.k2.", "h1.k!.AAAA", "h1.k2.AAAA", "x1.k2." + blob, h + "=", "h1.k2." + "A".repeat(600)]) {
    assert.equal(parseHandle(bad) === null || !(await unsealHandle(ring, bad)).ok, true, bad.slice(0, 20));
  }
});

test("Authorization header parsing", async () => {
  const secret = new Uint8Array(32).fill(7);
  const value = await authorizationHeader(secret, T0, new Uint8Array(16), utf8("{}"));
  const a = parseAuthorization(value)!;
  assert.equal(a.ts, T0);
  assert.equal(a.tsText, String(T0));
  assert.ok(parseAuthorization(value.replace(/, /g, ",")), "comma without space accepted");
  assert.equal(parseAuthorization(undefined), null);
  assert.equal(parseAuthorization(value.replace("S2A1", "S2A2")), null);
  assert.equal(parseAuthorization(value.replace(/sig=.*/, "sig=abc")), null);
  assert.equal(parseAuthorization(value.replace(/ts=\d+/, "ts=-5")), null);
  assert.equal(parseAuthorization(value + ", extra=1"), null);
});

test("clock skew window is ±120 s", () => {
  assert.ok(withinSkew(T0 - 120, T0));
  assert.ok(withinSkew(T0 + 120, T0));
  assert.ok(!withinSkew(T0 - 121, T0));
  assert.ok(!withinSkew(T0 + 121, T0));
});

test("payloads for every push kind × handle kind × reason", () => {
  const voip = DATA;
  const alert: HandleData = { ...DATA, kind: "alert", env: "sandbox" };
  const data = { t: "x" };
  // ring → voip
  let r = buildApnsRequest(voip, { kind: "ring", reason: null, collapse: "c", ttl: null, data }, T0);
  assert.ok(r.ok);
  assert.equal(r.request.host, "api.push.apple.com");
  assert.equal(r.request.headers["apns-push-type"], "voip");
  assert.equal(r.request.headers["apns-topic"], "io.github.miunoo.ahoy.voip");
  assert.equal(r.request.headers["apns-expiration"], String(T0 + 30));
  assert.equal(r.request.headers["apns-collapse-id"], undefined, "no collapse on voip");
  assert.ok(!("aps" in JSON.parse(r.request.body)));
  // ring → alert
  r = buildApnsRequest(alert, { kind: "ring", reason: null, collapse: "c", ttl: 30, data }, T0);
  assert.ok(r.ok);
  assert.equal(r.request.host, "api.sandbox.push.apple.com");
  assert.equal(r.request.headers["apns-topic"], "io.github.miunoo.ahoy");
  assert.equal(r.request.headers["apns-expiration"], String(T0 + 600));
  assert.equal(r.request.headers["apns-collapse-id"], "c");
  const aps = JSON.parse(r.request.body).aps;
  assert.equal(aps.alert["loc-key"], "PUSH_BODY_RING");
  assert.equal(aps["interruption-level"], "time-sensitive");
  assert.equal(aps.category, "REPORT");
  // notice → alert / voip
  for (const reason of Object.keys(NOTICE_TEMPLATES) as NoticeReason[]) {
    const n = buildApnsRequest(alert, { kind: "notice", reason, collapse: null, ttl: null, data }, T0);
    assert.ok(n.ok);
    const b = JSON.parse(n.request.body);
    assert.equal(b.aps.alert["loc-key"], NOTICE_TEMPLATES[reason].locKey);
    assert.equal(b.aps.alert["title-loc-key"], "PUSH_TITLE");
    assert.equal(b.aps["interruption-level"], NOTICE_TEMPLATES[reason].level);
    assert.equal(b.aps.category, reason === "missed" ? "REPORT" : undefined);
    assert.equal(b.s2a.reason, reason);
    assert.equal(n.request.headers["apns-expiration"], String(T0 + 600));
    assert.deepEqual(buildApnsRequest(voip, { kind: "notice", reason, collapse: null, ttl: null, data }, T0), { ok: false, code: "wrong_kind" });
  }
});

test("JWT: ES256 signature verifies with the public key", async () => {
  const pair = (await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"])) as CryptoKeyPair;
  const jwt = await signJwt(pair.privateKey, "TEAMID1234", "KEYID12345", T0);
  const [h, c, s] = jwt.split(".");
  assert.deepEqual(JSON.parse(new TextDecoder().decode(fromB64url(h!)!)), { alg: "ES256", kid: "KEYID12345" });
  assert.deepEqual(JSON.parse(new TextDecoder().decode(fromB64url(c!)!)), { iss: "TEAMID1234", iat: T0 });
  assert.equal(fromB64url(s!)!.length, 64);
  assert.ok(await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, pair.publicKey, fromB64url(s!)!.slice().buffer, utf8(h + "." + c).slice().buffer));

  // Round trip through a PEM p8, as APNS_PRIVATE_KEY is supplied (with literal \n, as env files often have).
  const der = new Uint8Array(await crypto.subtle.exportKey("pkcs8", pair.privateKey));
  const pem = "-----BEGIN PRIVATE KEY-----\\n" + Buffer.from(der).toString("base64") + "\\n-----END PRIVATE KEY-----";
  const key = await importP8(pem);
  const jwt2 = await signJwt(key, "TEAMID1234", "KEYID12345", T0);
  const [h2, c2, s2] = jwt2.split(".");
  assert.ok(await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, pair.publicKey, fromB64url(s2!)!.slice().buffer, utf8(h2 + "." + c2).slice().buffer));
  await assert.rejects(importP8("not a key"));
});

test("JWT caching: reuse under 40 min, refresh at 40, forced refresh once on ExpiredProviderToken", async () => {
  const pair = (await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"])) as CryptoKeyPair;
  const jwt = new CachedJwt(pair.privateKey, "TEAMID1234", "KEYID12345");
  const iatOf = (t: string) => JSON.parse(new TextDecoder().decode(fromB64url(t.split(".")[1]!)!)).iat as number;
  const start = Math.floor(T0 / JWT_REFRESH_SECONDS) * JWT_REFRESH_SECONDS + 100;
  const a = await jwt.get(start);
  assert.equal(iatOf(a), start - 100, "iat aligned to a 40-minute bucket");
  assert.equal(await jwt.get(start + 60), a);
  assert.equal(await jwt.get(start - 100 + JWT_REFRESH_SECONDS - 1), a, "still cached just under 40 min");
  const b = await jwt.get(start - 100 + JWT_REFRESH_SECONDS);
  assert.notEqual(b, a);
  assert.equal(iatOf(b), start - 100 + JWT_REFRESH_SECONDS);

  // ExpiredProviderToken: concurrent callers holding the same failed token share one refresh.
  const now = start + JWT_REFRESH_SECONDS + 5;
  const [c1, c2] = await Promise.all([jwt.refreshAfterExpired(b, now), jwt.refreshAfterExpired(b, now)]);
  assert.equal(c1, c2);
  assert.equal(iatOf(c1), now);
  // A caller reporting an older token does not mint again.
  assert.equal(await jwt.refreshAfterExpired(a, now + 1), c1);
});

test("APNs response mapping", () => {
  assert.deepEqual(mapApnsResponse(200, undefined), { status: 200, code: null });
  assert.equal(mapApnsResponse(410, "Unregistered").code, "unregistered");
  assert.equal(mapApnsResponse(410, "ExpiredToken").code, "unregistered");
  assert.equal(mapApnsResponse(400, "BadDeviceToken").status, 410);
  assert.equal(mapApnsResponse(400, "DeviceTokenNotForTopic").code, "token_not_for_topic");
  assert.equal(mapApnsResponse(400, "BadTopic").code, "relay_bug");
  assert.equal(mapApnsResponse(403, "InvalidProviderToken").status, 502);
  assert.deepEqual(mapApnsResponse(429, "TooManyRequests"), { status: 429, code: "rate_limited", retryAfter: 60, scope: "token" });
  assert.equal(mapApnsResponse(500, undefined).status, 503);
  assert.equal(mapApnsResponse(503, undefined).code, "apns_unavailable");
  assert.equal(mapApnsResponse(404, "BadPath").code, "relay_bug");
});

test("rate limiter: fixed windows, retry-after, bounded memory", async () => {
  const rl = new MemoryRateLimiter(4);
  const w = 600;
  const t = Math.floor(T0 / w) * w;
  for (let i = 0; i < 3; i++) assert.ok((await rl.hit("a", 3, w, t + i)).ok);
  const d = await rl.hit("a", 3, w, t + 10);
  assert.deepEqual(d, { ok: false, retryAfter: w - 10 });
  assert.ok((await rl.hit("b", 3, w, t + 10)).ok, "keys are independent");
  assert.ok((await rl.hit("a", 3, w, t + w)).ok, "next window resets");
  for (let i = 0; i < 10; i++) await rl.hit("k" + i, 3, w, t + w);
  assert.ok(rl.size <= 4);
});

test("nonce cache", () => {
  const nc = new NonceCache(240, 3);
  assert.ok(nc.checkAndAdd("n1", T0));
  assert.ok(!nc.checkAndAdd("n1", T0 + 239));
  assert.ok(nc.checkAndAdd("n1", T0 + 241), "expired entries may repeat");
  for (let i = 0; i < 10; i++) nc.checkAndAdd("x" + i, T0);
});

test("config parsing", () => {
  const keys = "k1:" + Buffer.alloc(32, 1).toString("base64");
  const c = parseConfig({ RELAY_APNS: "fake", RELAY_KEYS: keys });
  assert.equal(c.currentKid, "k1");
  assert.deepEqual(c.bundles, ["io.github.miunoo.ahoy"]);
  assert.deepEqual(c.envs, ["sandbox", "production"]);
  assert.equal(c.rate.ringPer10Min, 6);
  assert.equal(c.probe, false);
  const secretValue = "SECRETVALUE";
  const bad: [Record<string, string>, RegExp][] = [
    [{ RELAY_APNS: "fake" }, /RELAY_KEYS is required/],
    [{ RELAY_APNS: "fake", RELAY_KEYS: "k1:" + secretValue }, /32 bytes/],
    [{ RELAY_APNS: "fake", RELAY_KEYS: keys, RELAY_CURRENT_KID: "k9" }, /RELAY_CURRENT_KID/],
    [{ RELAY_APNS: "live", RELAY_KEYS: keys }, /APNS_TEAM_ID/],
    [{ RELAY_APNS: "fake", RELAY_KEYS: keys, RELAY_ENVS: "staging" }, /RELAY_ENVS/],
    [{ RELAY_APNS: "fake", RELAY_KEYS: keys, RELAY_DENY: "xyz" }, /RELAY_DENY/],
    [{ RELAY_APNS: "maybe", RELAY_KEYS: keys }, /RELAY_APNS/],
  ];
  for (const [env, re] of bad) {
    assert.throws(() => parseConfig(env), (e: unknown) => e instanceof ConfigError && re.test(e.message) && !e.message.includes(secretValue));
  }
  const live = parseConfig({ RELAY_KEYS: keys, APNS_TEAM_ID: "ABCDE12345", APNS_KEY_ID: "XYZ9876543", APNS_PRIVATE_KEY: "pem", RELAY_ENVS: "production", RELAY_PROBE: "on" });
  assert.equal(live.apnsMode, "live");
  assert.deepEqual(live.envs, ["production"]);
  assert.ok(live.probe);
});
