// SPDX-License-Identifier: AGPL-3.0-only
// End-to-end smoke test against a running relay.
//
//   node scripts/smoke.ts http://127.0.0.1:8787          # relay in fake mode: full chain
//   node scripts/smoke.ts https://relay.example.com --info # any relay: GET /v1/info only
//
// Full mode: register (voip + alert) → signed push → read /_fake/pushes → script a 410
// → push again → expect 410 unregistered. Exits non-zero on any mismatch.

import { authorizationHeader } from "../src/core/auth.ts";
import { fromB64url, hex, utf8 } from "../src/core/bytes.ts";

const base = (process.argv[2] ?? "").replace(/\/+$/, "");
if (!/^https?:\/\//.test(base)) {
  console.error("usage: node scripts/smoke.ts <base-url> [--info]");
  process.exit(2);
}

let failures = 0;
function check(label: string, ok: boolean, detail = ""): void {
  console.log(`${ok ? "ok  " : "FAIL"} ${label}${detail ? "  " + detail : ""}`);
  if (!ok) failures++;
}

async function call(method: string, path: string, body?: unknown, headers: Record<string, string> = {}) {
  const text = body === undefined ? undefined : typeof body === "string" ? body : JSON.stringify(body);
  const res = await fetch(base + path, {
    method,
    headers: text === undefined ? headers : { "content-type": "application/json", ...headers },
    body: text,
  });
  const json = (await res.json().catch(() => null)) as any;
  return { status: res.status, json, relayHeader: res.headers.get("s2a-relay") };
}

async function signedPush(reg: { handle: string; secret: string }, fields: Record<string, unknown>) {
  const body = JSON.stringify({ v: 1, handle: reg.handle, ...fields });
  const auth = await authorizationHeader(fromB64url(reg.secret)!, Math.floor(Date.now() / 1000), crypto.getRandomValues(new Uint8Array(16)), utf8(body));
  return call("POST", "/v1/push", body, { authorization: auth });
}

const info = await call("GET", "/v1/info");
check("GET /v1/info", info.status === 200 && info.json?.v === 1 && info.relayHeader === "1", JSON.stringify(info.json));
if (process.argv.includes("--info")) process.exit(failures ? 1 : 0);

const bundle = info.json.bundles[0];
const env = info.json.envs[0];
check("fake mode reset", (await call("POST", "/_fake/reset", {})).status === 200, "(the relay must run with RELAY_APNS=fake)");

const voipToken = hex(crypto.getRandomValues(new Uint8Array(32)));
const alertToken = hex(crypto.getRandomValues(new Uint8Array(32)));
const voip = await call("POST", "/v1/register", { v: 1, token: voipToken, kind: "voip", env, bundle, attest: null });
check("register voip", voip.status === 200 && voip.json.handle?.startsWith("h1.") && voip.json.secret?.length === 43);
const alert = await call("POST", "/v1/register", { v: 1, token: alertToken, kind: "alert", env, bundle });
check("register alert", alert.status === 200);

const ring = await signedPush(voip.json, { kind: "ring", data: { t: "task-1", r: "task-1.abc123" } });
check("push ring → voip", ring.status === 200 && ring.json.ok === true, JSON.stringify(ring.json));
const notice = await signedPush(alert.json, { kind: "notice", reason: "done", collapse: "task-1", data: { t: "task-1" } });
check("push notice → alert", notice.status === 200, JSON.stringify(notice.json));
const wrong = await signedPush(voip.json, { kind: "notice", reason: "done" });
check("notice → voip refused", wrong.status === 409 && wrong.json.error.code === "wrong_kind");

const pushes = (await call("GET", "/_fake/pushes")).json.pushes as any[];
check("fake APNs recorded 2 pushes", pushes.length === 2, `got ${pushes.length}`);
const p0 = pushes[0];
check("ring went to the voip topic", p0?.token === voipToken && p0?.headers["apns-push-type"] === "voip" && p0?.headers["apns-topic"] === bundle + ".voip" && p0?.jwt_ok === true);
check("ring body carries data", p0?.body?.s2a?.k === "ring" && p0?.body?.s2a?.d?.t === "task-1");
const p1 = pushes[1];
check("notice is a fixed-template alert", p1?.headers["apns-collapse-id"] === "task-1" && p1?.body?.aps?.alert?.["loc-key"] === "PUSH_BODY_DONE");

check("script 410 for the voip token", (await call("POST", "/_fake/script", { token: voipToken, status: 410, reason: "Unregistered", times: 1 })).status === 200);
const gone = await signedPush(voip.json, { kind: "ring", data: { t: "task-2" } });
check("push after 410 → 410 unregistered", gone.status === 410 && gone.json.error.code === "unregistered", JSON.stringify(gone.json));
const badSig = await call("POST", "/v1/push", JSON.stringify({ v: 1, handle: voip.json.handle, kind: "ring" }), { authorization: "S2A1 ts=1, nonce=AAAAAAAAAAAAAAAAAAAAAA, sig=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" });
check("bad signature → 401", badSig.status === 401 && badSig.json.error.code === "bad_signature");

console.log(failures ? `${failures} check(s) failed` : "all checks passed");
process.exit(failures ? 1 : 0);
