// SPDX-License-Identifier: AGPL-3.0-only
import { readFileSync } from "node:fs";
import { authorizationHeader } from "../src/core/auth.ts";
import { fromB64url, utf8 } from "../src/core/bytes.ts";
import { createDeps, handle, type Deps, type LogRecord, type PlatformDeps, type RelayResponse } from "../src/core/api.ts";
import { parseConfig, type Env } from "../src/core/config.ts";
import { TEST_CURRENT_KID, TEST_RELAY_KEYS } from "../scripts/vectors.ts";

export const T0 = 1733390000;

export function loadVectors(): any {
  return JSON.parse(readFileSync(new URL("../testvectors/v1.json", import.meta.url), "utf8"));
}

export interface TestRelay {
  deps: Deps;
  clock: { now: number };
  logs: LogRecord[];
}

export async function makeRelay(env: Env = {}, p: PlatformDeps = {}): Promise<TestRelay> {
  const clock = { now: T0 };
  const logs: LogRecord[] = [];
  const config = parseConfig({ RELAY_APNS: "fake", RELAY_KEYS: TEST_RELAY_KEYS, RELAY_CURRENT_KID: TEST_CURRENT_KID, ...env });
  const deps = await createDeps(config, { now: () => clock.now, log: (r) => logs.push(r), ...p });
  return { deps, clock, logs };
}

export function json(res: RelayResponse): any {
  return JSON.parse(res.body);
}

export async function post(r: TestRelay, path: string, body: unknown, headers: Record<string, string> = {}, ip = "198.51.100.7"): Promise<RelayResponse> {
  const text = typeof body === "string" ? body : JSON.stringify(body);
  return handle({ method: "POST", path, headers: { "content-type": "application/json", ...headers }, body: utf8(text), ip }, r.deps);
}

export async function get(r: TestRelay, path: string): Promise<RelayResponse> {
  return handle({ method: "GET", path, headers: {}, body: new Uint8Array(0), ip: "198.51.100.7" }, r.deps);
}

let tokenCounter = 0;
export function newToken(): string {
  tokenCounter++;
  return tokenCounter.toString(16).padStart(8, "0").repeat(8);
}

export async function register(r: TestRelay, kind: "voip" | "alert" = "voip", token = newToken(), env = "production"): Promise<{ handle: string; secret: string; token: string }> {
  const res = await post(r, "/v1/register", { v: 1, token, kind, env, bundle: "io.github.miunoo.ahoy", attest: null });
  if (res.status !== 200) throw new Error("register failed: " + res.body);
  const j = json(res);
  return { handle: j.handle, secret: j.secret, token };
}

let nonceCounter = 0;
export async function push(
  r: TestRelay,
  reg: { handle: string; secret: string },
  fields: Record<string, unknown>,
  opts: { ts?: number; ip?: string; secret?: string; nonce?: Uint8Array; raw?: string } = {},
): Promise<RelayResponse> {
  const body = opts.raw ?? JSON.stringify({ v: 1, handle: reg.handle, ...fields });
  const nonce = opts.nonce ?? (() => {
    const n = new Uint8Array(16);
    new DataView(n.buffer).setUint32(0, ++nonceCounter);
    return n;
  })();
  const auth = await authorizationHeader(fromB64url(opts.secret ?? reg.secret)!, opts.ts ?? r.clock.now, nonce, utf8(body));
  return post(r, "/v1/push", body, { authorization: auth }, opts.ip);
}
