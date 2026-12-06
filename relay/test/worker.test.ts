// SPDX-License-Identifier: AGPL-3.0-only
// Cloudflare Worker entry, the fetch adapter, the fetch-based APNs transport and the
// standalone probe worker, exercised with Web-standard Request/Response in Node.
import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { resetWorkerForTests } from "../src/adapters/worker.ts";
import probeWorker from "../src/adapters/probe-worker.ts";
import { FetchTransport } from "../src/adapters/fetch-transport.ts";
import { readCapped } from "../src/adapters/fetch.ts";
import { authorizationHeader } from "../src/core/auth.ts";
import { fromB64url, utf8 } from "../src/core/bytes.ts";
import { TEST_CURRENT_KID, TEST_RELAY_KEYS } from "../scripts/vectors.ts";

const FAKE_ENV = { RELAY_APNS: "fake", RELAY_ALLOW_FAKE: "on", RELAY_KEYS: TEST_RELAY_KEYS, RELAY_CURRENT_KID: TEST_CURRENT_KID, RELAY_LOG: "off" };

function req(path: string, init: RequestInit & { ip?: string } = {}): Request {
  const headers = new Headers(init.headers);
  headers.set("cf-connecting-ip", init.ip ?? "198.51.100.1");
  return new Request("https://relay.example.invalid" + path, { ...init, headers });
}

test("worker: register → push → fake record → scripted 410", async () => {
  resetWorkerForTests();
  const info = await worker.fetch(req("/v1/info"), FAKE_ENV);
  assert.equal(info.status, 200);
  assert.equal(info.headers.get("s2a-relay"), "1");
  const token = "fe".repeat(32);
  const reg = await worker.fetch(
    req("/v1/register", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ v: 1, token, kind: "alert", env: "production", bundle: "io.github.miunoo.ahoy" }) }),
    FAKE_ENV,
  );
  assert.equal(reg.status, 200);
  const { handle, secret } = (await reg.json()) as any;
  const push = async () => {
    const body = JSON.stringify({ v: 1, handle, kind: "notice", reason: "missed", collapse: "t1", data: { t: "t1" } });
    const auth = await authorizationHeader(fromB64url(secret)!, Math.floor(Date.now() / 1000), crypto.getRandomValues(new Uint8Array(16)), utf8(body));
    return worker.fetch(req("/v1/push", { method: "POST", headers: { "content-type": "application/json", authorization: auth }, body }), FAKE_ENV);
  };
  assert.equal((await push()).status, 200);
  const pushes = ((await (await worker.fetch(req("/_fake/pushes"), FAKE_ENV)).json()) as any).pushes;
  assert.equal(pushes.length, 1);
  assert.equal(pushes[0].body.aps.alert["loc-key"], "PUSH_BODY_MISSED");
  await worker.fetch(req("/_fake/script", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ token, status: 410 }) }), FAKE_ENV);
  const gone = await push();
  assert.equal(gone.status, 410);
});

test("worker: rate limit keys on CF-Connecting-IP by default", async () => {
  resetWorkerForTests();
  const env = { ...FAKE_ENV, RELAY_RATE_IP_REGISTER_PER_HOUR: "1" };
  const reg = (ip: string, t: string) =>
    worker.fetch(req("/v1/register", { ip, method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ v: 1, token: t.repeat(64), kind: "voip", env: "sandbox", bundle: "io.github.miunoo.ahoy" }) }), env);
  assert.equal((await reg("192.0.2.1", "a")).status, 200);
  assert.equal((await reg("192.0.2.1", "b")).status, 429);
  assert.equal((await reg("192.0.2.2", "c")).status, 200);
});

test("worker: refuses fake mode without RELAY_ALLOW_FAKE, and bad config gives a generic 500", async () => {
  resetWorkerForTests();
  const logs: string[] = [];
  const orig = console.log;
  console.log = (s: string) => logs.push(s);
  try {
    const res = await worker.fetch(req("/v1/info"), { ...FAKE_ENV, RELAY_ALLOW_FAKE: undefined });
    assert.equal(res.status, 500);
    assert.deepEqual(await res.json(), { error: { code: "internal" } });
    resetWorkerForTests();
    const res2 = await worker.fetch(req("/v1/info"), { RELAY_KEYS: "k1:not-a-key-SECRET" });
    assert.equal(res2.status, 500);
  } finally {
    console.log = orig;
  }
  assert.ok(logs.some((l) => l.includes("RELAY_ALLOW_FAKE")));
  assert.ok(!logs.join("").includes("SECRET"));
  resetWorkerForTests();
});

test("worker: body cap by Content-Length and by stream", async () => {
  resetWorkerForTests();
  const big = await worker.fetch(req("/v1/register", { method: "POST", headers: { "content-type": "application/json" }, body: "x".repeat(3000) }), FAKE_ENV);
  assert.equal(big.status, 413);
  let pulled = 0;
  const endless = new ReadableStream<Uint8Array>({
    pull(c) {
      pulled++;
      c.enqueue(new Uint8Array(1000));
    },
  });
  const capped = await readCapped(endless, 2048);
  assert.equal(capped.length, 2049);
  assert.ok(pulled < 10, "stopped reading early");
});

test("fetch transport: request shape, reason parsing, timeout, error text has no token", async () => {
  const calls: { url: string; init: RequestInit }[] = [];
  const ok = new FetchTransport(async (url, init) => {
    calls.push({ url, init });
    return new Response(JSON.stringify({ reason: "BadDeviceToken" }), { status: 400, headers: { "apns-id": "X-1" } });
  });
  const token = "ab".repeat(32);
  const res = await ok.send({ host: "api.push.apple.com", path: "/3/device/" + token, headers: { "apns-topic": "t", authorization: "bearer j" }, body: "{}", timeoutMs: 1000 });
  assert.deepEqual(res, { status: 400, reason: "BadDeviceToken", apnsId: "X-1" });
  assert.equal(calls[0]!.url, "https://api.push.apple.com/3/device/" + token);
  assert.equal(calls[0]!.init.method, "POST");
  assert.equal((calls[0]!.init.headers as Record<string, string>)["apns-topic"], "t");

  const slow = new FetchTransport((_u, init) => new Promise((_, rej) => init.signal!.addEventListener("abort", () => rej(init.signal!.reason))));
  await assert.rejects(slow.send({ host: "h", path: "/3/device/" + token, headers: {}, body: "{}", timeoutMs: 50 }), (e: any) => e.timeout === true);

  const broken = new FetchTransport(async (u) => {
    throw new TypeError("network error fetching " + u);
  });
  await assert.rejects(broken.send({ host: "h", path: "/3/device/" + token, headers: {}, body: "{}", timeoutMs: 50 }), (e: any) => e.timeout === false && !e.message.includes(token));
});

test("probe worker: reports status/reason or the fetch error per host", async () => {
  const orig = globalThis.fetch;
  globalThis.fetch = (async (url: string | URL | Request) => {
    const u = String(url);
    if (u.includes("sandbox")) return new Response(JSON.stringify({ reason: "MissingProviderToken" }), { status: 403 });
    throw new TypeError("fetch failed");
  }) as typeof fetch;
  try {
    const res = await probeWorker.fetch(new Request("https://probe.example.invalid/"));
    const j = (await res.json()) as any;
    assert.equal(j.verdict, "apns_not_reachable");
    assert.equal(j.results[0].host, "api.sandbox.push.apple.com");
    assert.equal(j.results[0].status, 403);
    assert.equal(j.results[0].reason, "MissingProviderToken");
    assert.equal(j.results[0].http2_ok, true);
    assert.equal(j.results[1].http2_ok, false);
    assert.match(j.results[1].error, /fetch failed/);
    assert.equal((await probeWorker.fetch(new Request("https://probe.example.invalid/", { method: "POST" }))).status, 405);
  } finally {
    globalThis.fetch = orig;
  }
});
