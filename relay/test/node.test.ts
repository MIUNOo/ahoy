// SPDX-License-Identifier: AGPL-3.0-only
// Node adapter integration: real HTTP server + fake APNs (register → push → recorded
// payload, scripted 410, body cap), and the HTTP/2 transport against a local h2c server.
import { test } from "node:test";
import assert from "node:assert/strict";
import http2 from "node:http2";
import type { AddressInfo } from "node:net";
import { createNodeServer, Http2Transport, listen } from "../src/adapters/node.ts";
import { authorizationHeader } from "../src/core/auth.ts";
import { fromB64url, utf8 } from "../src/core/bytes.ts";
import { makeRelay } from "./helpers.ts";

async function startRelay() {
  const r = await makeRelay();
  r.clock.now = Math.floor(Date.now() / 1000);
  const server = createNodeServer(r.deps);
  const addr = await listen(server, 0, "127.0.0.1");
  const base = `http://127.0.0.1:${addr.port}`;
  return { r, server, base };
}

test("node server: register → push → /_fake/pushes, scripted 410", async () => {
  const { server, base, r } = await startRelay();
  try {
    const info = await fetch(base + "/v1/info");
    assert.equal(info.status, 200);
    assert.equal(info.headers.get("s2a-relay"), "1");

    const token = "c0ffee".repeat(10) + "abcd";
    const reg = await fetch(base + "/v1/register", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ v: 1, token, kind: "voip", env: "sandbox", bundle: "io.github.miunoo.ahoy", attest: null }),
    });
    assert.equal(reg.status, 200);
    const { handle, secret } = (await reg.json()) as any;

    const sendPush = async (fields: object) => {
      const body = JSON.stringify({ v: 1, handle, ...fields });
      const auth = await authorizationHeader(fromB64url(secret)!, r.clock.now, crypto.getRandomValues(new Uint8Array(16)), utf8(body));
      return fetch(base + "/v1/push?ignored=1", { method: "POST", headers: { "content-type": "application/json", authorization: auth }, body });
    };
    const res = await sendPush({ kind: "ring", data: { t: "task-9", r: "task-9.0a0b0c" } });
    assert.equal(res.status, 200);
    const pushes = ((await (await fetch(base + "/_fake/pushes")).json()) as any).pushes;
    assert.equal(pushes.length, 1);
    assert.equal(pushes[0].token, token);
    assert.equal(pushes[0].host, "api.sandbox.push.apple.com");
    assert.equal(pushes[0].headers["apns-topic"], "io.github.miunoo.ahoy.voip");
    assert.equal(pushes[0].jwt_ok, true);
    assert.deepEqual(pushes[0].body.s2a.d, { t: "task-9", r: "task-9.0a0b0c" });

    const script = await fetch(base + "/_fake/script", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ token, status: 410, reason: "Unregistered" }) });
    assert.equal(script.status, 200);
    const gone = await sendPush({ kind: "ring" });
    assert.equal(gone.status, 410);
    assert.deepEqual(await gone.json(), { error: { code: "unregistered" } });
  } finally {
    server.close();
  }
});

test("node server: body cap enforced while streaming and by Content-Length", async () => {
  const { server, base } = await startRelay();
  try {
    const big = "x".repeat(5000);
    const declared = await fetch(base + "/v1/register", { method: "POST", headers: { "content-type": "application/json" }, body: big });
    assert.equal(declared.status, 413);
    // Chunked upload without Content-Length.
    const stream = new ReadableStream<Uint8Array>({
      start(c) {
        for (let i = 0; i < 10; i++) c.enqueue(utf8("y".repeat(1000)));
        c.close();
      },
    });
    const chunked = await fetch(base + "/v1/register", { method: "POST", headers: { "content-type": "application/json" }, body: stream, duplex: "half" } as RequestInit);
    assert.equal(chunked.status, 413);
    assert.deepEqual(await chunked.json(), { error: { code: "payload_too_large" } });
  } finally {
    server.close();
  }
});

test("node server: client IP from a configured header uses the last entry", async () => {
  const r = await makeRelay({ RELAY_CLIENT_IP_HEADER: "X-Forwarded-For", RELAY_RATE_IP_REGISTER_PER_HOUR: "1" });
  const server = createNodeServer(r.deps);
  const { port } = await listen(server, 0, "127.0.0.1");
  try {
    const reg = (xff: string, t: string) =>
      fetch(`http://127.0.0.1:${port}/v1/register`, {
        method: "POST",
        headers: { "content-type": "application/json", "x-forwarded-for": xff },
        body: JSON.stringify({ v: 1, token: t.repeat(64), kind: "voip", env: "sandbox", bundle: "io.github.miunoo.ahoy" }),
      });
    assert.equal((await reg("1.1.1.1, 10.0.0.1", "a")).status, 200);
    assert.equal((await reg("2.2.2.2, 10.0.0.1", "b")).status, 429, "spoofed first entry ignored");
    assert.equal((await reg("10.0.0.2", "c")).status, 200);
  } finally {
    server.close();
  }
});

async function h2cServer(handler: (stream: http2.ServerHttp2Stream, headers: http2.IncomingHttpHeaders) => void) {
  const server = http2.createServer();
  const sessions: http2.ServerHttp2Session[] = [];
  server.on("session", (s) => sessions.push(s));
  server.on("stream", (stream, headers) => handler(stream, headers));
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  const port = (server.address() as AddressInfo).port;
  return { server, sessions, origin: `http://127.0.0.1:${port}` };
}

const REQ = { host: "api.sandbox.push.apple.com", path: "/3/device/" + "ab".repeat(32), headers: { "apns-push-type": "voip", authorization: "bearer x" }, body: "{}", timeoutMs: 2000 };

test("http2 transport: request shape, session reuse, error body, GOAWAY reconnect, timeout", async () => {
  let mode: "ok" | "gone" | "hang" = "ok";
  const seen: http2.IncomingHttpHeaders[] = [];
  const { server, sessions, origin } = await h2cServer((stream, headers) => {
    seen.push(headers);
    let body = "";
    stream.on("data", (c) => (body += c));
    stream.on("end", () => {
      if (mode === "hang") return;
      if (mode === "gone") {
        stream.respond({ ":status": 410, "apns-id": "ID-2" });
        stream.end(JSON.stringify({ reason: "Unregistered", timestamp: 1 }));
        return;
      }
      stream.respond({ ":status": 200, "apns-id": "ID-1" });
      stream.end(body === "{}" ? "" : "unexpected");
    });
  });
  const t = new Http2Transport({ originFor: () => origin });
  try {
    assert.deepEqual(await t.send(REQ), { status: 200, reason: undefined, apnsId: "ID-1" });
    assert.equal(seen[0]![":method"], "POST");
    assert.equal(seen[0]![":path"], REQ.path);
    assert.equal(seen[0]!["apns-push-type"], "voip");
    assert.equal(seen[0]!.authorization, "bearer x");
    await t.send(REQ);
    assert.equal(t.opened, 1, "one session reused");
    mode = "gone";
    assert.deepEqual(await t.send(REQ), { status: 410, reason: "Unregistered", apnsId: "ID-2" });

    // Server sends GOAWAY: the next request opens a new session.
    mode = "ok";
    sessions[0]!.goaway();
    await new Promise((r) => setTimeout(r, 50));
    assert.equal((await t.send(REQ)).status, 200);
    assert.equal(t.opened, 2);

    mode = "hang";
    await assert.rejects(t.send({ ...REQ, timeoutMs: 100 }), (e: any) => e.name === "TransportError" && e.timeout === true);
  } finally {
    t.close();
    for (const s of sessions) s.destroy();
    server.close();
  }
});

test("http2 transport: connection refused is a transport error", async () => {
  const t = new Http2Transport({ originFor: () => "http://127.0.0.1:1" });
  await assert.rejects(t.send(REQ), (e: any) => e.name === "TransportError" && !String(e.message).includes("abab"));
  t.close();
});
