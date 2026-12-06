// SPDX-License-Identifier: AGPL-3.0-only
// The relay's HTTP API as a pure function (design §1.1, §4.2):
//   handle({method, path, headers, body, ip}, deps) → {status, headers, body}
// Adapters (Node, Cloudflare Workers, any fetch runtime) translate to and from this.
//
// Privacy rules enforced here: no token, handle, secret, data or IP address is ever
// logged or echoed back; error bodies carry only a code. Rate-limit keys are HMACs.

import { b64url, fromUtf8, hex, utf8 } from "./bytes.ts";
import { CLOCK_SKEW_SECONDS, parseAuthorization, verifySignature, withinSkew } from "./auth.ts";
import {
  CachedJwt,
  importP8,
  mapApnsResponse,
  TIMEOUT_RESULT,
  type ApnsTransport,
  type JwtSource,
  type MappedResult,
  type TransportResponse,
} from "./apns.ts";
import type { Config } from "./config.ts";
import {
  parseHandle,
  sealHandle,
  secretBytes,
  secretFor,
  TOKEN_RE,
  unsealHandle,
  HANDLE_MAX_LEN,
  type ApnsEnv,
  type HandleKind,
} from "./handle.ts";
import { buildKeyRing, hmac, hmacKey, type KeyRing } from "./keys.ts";
import { APNS_HOSTS, NOTICE_TEMPLATES, TTL, buildApnsRequest, type NoticeReason, type PushData, type PushInput } from "./payload.ts";
import { MemoryRateLimiter, NonceCache, type RateLimiter } from "./ratelimit.ts";
import { FAKE_KEY_ID, FAKE_TEAM_ID, FakeApns, parseScriptRule } from "../fake/apns.ts";

export const BODY_MAX = 2048;
export const DATA_MAX = 256;
export const DATA_MAX_KEYS = 6;
export const COLLAPSE_RE = /^[A-Za-z0-9._-]{1,64}$/;
const DATA_KEY_RE = /^[a-z]{1,8}$/;

export interface RelayRequest {
  method: string;
  /** Path without query string. */
  path: string;
  /** Lowercase header names. */
  headers: Record<string, string | undefined>;
  /** Raw body. Adapters stop reading after BODY_MAX + 1 bytes. */
  body: Uint8Array;
  /** Client address as determined by the adapter (never logged). */
  ip: string;
}

export interface RelayResponse {
  status: number;
  headers: Record<string, string>;
  body: string;
}

export interface LogRecord {
  method: string;
  route: string;
  status: number;
  code?: string;
  kind?: string;
  handle_kind?: string;
  env?: string;
  apns_status?: number;
  apns_reason?: string;
  ms: number;
}

export interface Deps {
  config: Config;
  ring: KeyRing;
  transport: ApnsTransport;
  jwt: JwtSource;
  limiter: RateLimiter;
  nonces: NonceCache;
  now(): number;
  random(n: number): Uint8Array;
  log(rec: LogRecord): void;
  fake: FakeApns | null;
}

export interface PlatformDeps {
  /** Required in live mode; ignored in fake mode (the fake transport is used). */
  transport?: ApnsTransport;
  limiter?: RateLimiter;
  now?: () => number;
  random?: (n: number) => Uint8Array;
  log?: (rec: LogRecord) => void;
}

export function defaultLog(rec: LogRecord): void {
  console.log(JSON.stringify(rec));
}

export function defaultRandom(n: number): Uint8Array {
  return crypto.getRandomValues(new Uint8Array(n));
}

export async function createDeps(config: Config, p: PlatformDeps = {}): Promise<Deps> {
  const now = p.now ?? (() => Math.floor(Date.now() / 1000));
  const ring = await buildKeyRing(config.keys, config.currentKid);
  let transport: ApnsTransport;
  let jwt: JwtSource;
  let fake: FakeApns | null = null;
  if (config.apnsMode === "fake") {
    const pair = await FakeApns.generateKeyPair();
    fake = new FakeApns({ publicKey: pair.publicKey, now });
    transport = fake;
    jwt = new CachedJwt(pair.privateKey, FAKE_TEAM_ID, FAKE_KEY_ID);
  } else {
    if (!p.transport) throw new Error("live mode needs an APNs transport");
    if (!config.apns) throw new Error("live mode needs APNs credentials");
    transport = p.transport;
    jwt = new CachedJwt(await importP8(config.apns.privateKey), config.apns.teamId, config.apns.keyId);
  }
  const userLog = p.log ?? defaultLog;
  return {
    config,
    ring,
    transport,
    jwt,
    limiter: p.limiter ?? new MemoryRateLimiter(),
    nonces: new NonceCache(CLOCK_SKEW_SECONDS * 2),
    now,
    random: p.random ?? defaultRandom,
    log: config.log ? userLog : () => {},
    fake,
  };
}

// ---------------------------------------------------------------------------
// Responses
// ---------------------------------------------------------------------------

const BASE_HEADERS: Record<string, string> = {
  "content-type": "application/json; charset=utf-8",
  "s2a-relay": "1",
  "cache-control": "no-store",
  "x-content-type-options": "nosniff",
};

export function jsonResponse(status: number, body: unknown, extra: Record<string, string> = {}): RelayResponse {
  return { status, headers: { ...BASE_HEADERS, ...extra }, body: JSON.stringify(body) };
}

export interface ErrorExtra {
  retryAfter?: number;
  serverTime?: number;
  scope?: string;
  allow?: string;
}

export function errorResponse(status: number, code: string, x: ErrorExtra = {}): RelayResponse {
  const error: Record<string, unknown> = { code };
  const headers: Record<string, string> = {};
  if (x.retryAfter !== undefined) {
    error.retry_after = x.retryAfter;
    headers["retry-after"] = String(x.retryAfter);
  }
  if (x.serverTime !== undefined) error.server_time = x.serverTime;
  if (x.scope !== undefined) error.scope = x.scope;
  if (x.allow !== undefined) headers.allow = x.allow;
  return jsonResponse(status, { error }, headers);
}

class Reject extends Error {
  readonly response: RelayResponse;
  constructor(response: RelayResponse) {
    super("reject");
    this.response = response;
  }
}

function reject(status: number, code: string, x: ErrorExtra = {}): never {
  throw new Reject(errorResponse(status, code, x));
}

// ---------------------------------------------------------------------------
// Request helpers
// ---------------------------------------------------------------------------

function requireJsonBody(req: RelayRequest): Record<string, unknown> {
  const ct = (req.headers["content-type"] ?? "").split(";")[0]!.trim().toLowerCase();
  if (ct !== "application/json") reject(415, "unsupported_media_type");
  if (req.body.length > BODY_MAX) reject(413, "payload_too_large");
  let o: unknown;
  try {
    o = JSON.parse(fromUtf8(req.body));
  } catch {
    reject(400, "bad_request");
  }
  if (typeof o !== "object" || o === null || Array.isArray(o)) reject(400, "bad_request");
  return o as Record<string, unknown>;
}

function onlyKeys(o: Record<string, unknown>, allowed: readonly string[]): void {
  for (const k of Object.keys(o)) if (!allowed.includes(k)) reject(400, "bad_request");
}

/** `null` is treated as absent for optional fields, so clients may serialise None/nil. */
function opt(o: Record<string, unknown>, k: string): unknown {
  const v = o[k];
  return v === null ? undefined : v;
}

// Created lazily: Workers do not allow crypto work in the global scope.
let denyKeyPromise: Promise<CryptoKey> | null = null;

/** Deny hash for RELAY_DENY: hex(HMAC-SHA256(key="s2a-deny-v1", msg=lowercase token hex)). */
export async function denyHash(token: string): Promise<string> {
  denyKeyPromise ??= hmacKey(utf8("s2a-deny-v1"));
  return hex(await hmac(await denyKeyPromise, utf8(token.toLowerCase())));
}

async function isDenied(deps: Deps, token: string): Promise<boolean> {
  if (deps.config.deny.length === 0) return false;
  const h = await denyHash(token);
  return deps.config.deny.some((p) => h.startsWith(p));
}

async function rlKey(deps: Deps, scope: string, value: string): Promise<string> {
  // Always the current kid's rl_key, so one token counts once even if it holds
  // handles under several kids during a rotation.
  return scope + "|" + b64url((await hmac(deps.ring.current.rlKey, utf8(scope + "|" + value))).subarray(0, 16));
}

async function limit(deps: Deps, scope: string, value: string, max: number, window: number, errScope: string): Promise<void> {
  const d = await deps.limiter.hit(await rlKey(deps, scope, value), max, window, deps.now());
  if (!d.ok) reject(429, "rate_limited", { retryAfter: d.retryAfter, scope: errScope });
}

// ---------------------------------------------------------------------------
// Routes
// ---------------------------------------------------------------------------

function info(deps: Deps): RelayResponse {
  const c = deps.config;
  return jsonResponse(200, {
    v: 1,
    bundles: c.bundles,
    envs: c.envs,
    kinds: ["voip", "alert"],
    limits: {
      body_max: BODY_MAX,
      data_max: DATA_MAX,
      data_keys: DATA_MAX_KEYS,
      ring_ttl_max: TTL.ringMax,
      notice_ttl_max: TTL.noticeMax,
      clock_skew: CLOCK_SKEW_SECONDS,
      reregister_after: c.reregisterAfterDays * 86400,
      max_handle_age: c.maxHandleAgeDays * 86400,
      ring_per_10min: c.rate.ringPer10Min,
      notice_per_10min: c.rate.noticePer10Min,
      token_per_day: c.rate.tokenPerDay,
    },
  });
}

async function register(req: RelayRequest, deps: Deps, rec: Partial<LogRecord>): Promise<RelayResponse> {
  await limit(deps, "ip-reg", req.ip, deps.config.rate.ipRegisterPerHour, 3600, "ip");
  const o = requireJsonBody(req);
  onlyKeys(o, ["v", "token", "kind", "env", "bundle", "attest"]);
  if (o.v !== 1) reject(400, "bad_request");
  const { token, kind, env, bundle } = o;
  const attest = opt(o, "attest");
  if (typeof token !== "string" || !TOKEN_RE.test(token)) reject(400, "bad_request");
  if (kind !== "voip" && kind !== "alert") reject(400, "bad_request");
  if (env !== "sandbox" && env !== "production") reject(400, "bad_request");
  if (typeof bundle !== "string") reject(400, "bad_request");
  if (attest !== undefined && typeof attest !== "string") reject(400, "bad_request"); // reserved (App Attest, v2)
  rec.handle_kind = kind;
  rec.env = env;
  if (!deps.config.bundles.includes(bundle)) reject(400, "bundle_not_allowed");
  if (!deps.config.envs.includes(env)) reject(400, "env_not_allowed");
  const tok = token.toLowerCase();
  if (await isDenied(deps, tok)) reject(400, "bad_request");

  const keys = deps.ring.current;
  const iat = deps.now();
  const handle = await sealHandle(keys, { token: tok, kind: kind as HandleKind, env: env as ApnsEnv, bundle, iat }, deps.random(12));
  return jsonResponse(200, {
    handle,
    secret: await secretFor(keys, handle),
    kind,
    env,
    kid: keys.kid,
    iat,
    reregister_after: deps.config.reregisterAfterDays * 86400,
  });
}

interface PushBody {
  handle: string;
  input: PushInput;
}

function validatePushBody(o: Record<string, unknown>): PushBody {
  onlyKeys(o, ["v", "handle", "kind", "reason", "collapse", "ttl", "data"]);
  if (o.v !== 1) reject(400, "bad_request");
  const handle = o.handle;
  if (typeof handle !== "string" || handle.length === 0 || handle.length > HANDLE_MAX_LEN) reject(400, "bad_request");
  const kind = o.kind;
  if (kind !== "ring" && kind !== "notice") reject(400, "bad_request");

  const reason = opt(o, "reason");
  let noticeReason: NoticeReason | null = null;
  if (kind === "ring") {
    if (reason !== undefined && reason !== "ring") reject(400, "bad_request");
  } else {
    if (typeof reason !== "string" || !Object.hasOwn(NOTICE_TEMPLATES, reason)) reject(400, "bad_request");
    noticeReason = reason as NoticeReason;
  }

  const collapse = opt(o, "collapse");
  if (collapse !== undefined && (typeof collapse !== "string" || !COLLAPSE_RE.test(collapse))) reject(400, "bad_request");

  const ttl = opt(o, "ttl");
  const ttlMax = kind === "ring" ? TTL.ringMax : TTL.noticeMax;
  if (ttl !== undefined && (typeof ttl !== "number" || !Number.isInteger(ttl) || ttl < 1 || ttl > ttlMax)) reject(400, "bad_request");

  const rawData = opt(o, "data");
  const data: PushData = {};
  if (rawData !== undefined) {
    if (typeof rawData !== "object" || rawData === null || Array.isArray(rawData)) reject(400, "bad_data");
    const entries = Object.entries(rawData as Record<string, unknown>);
    if (entries.length > DATA_MAX_KEYS) reject(400, "bad_data");
    for (const [k, v] of entries) {
      if (!DATA_KEY_RE.test(k)) reject(400, "bad_data");
      if (typeof v === "string" || (typeof v === "number" && Number.isFinite(v))) data[k] = v;
      else reject(400, "bad_data");
    }
    if (utf8(JSON.stringify(data)).length > DATA_MAX) reject(400, "bad_data");
  }

  return {
    handle,
    input: {
      kind,
      reason: noticeReason,
      collapse: (collapse as string | undefined) ?? null,
      ttl: (ttl as number | undefined) ?? null,
      data,
    },
  };
}

async function push(req: RelayRequest, deps: Deps, rec: Partial<LogRecord>): Promise<RelayResponse> {
  const c = deps.config;
  await limit(deps, "ip-push", req.ip, c.rate.ipPushPer10Min, 600, "ip");
  const o = requireJsonBody(req);
  const { handle, input } = validatePushBody(o);
  rec.kind = input.kind;

  // Authenticate before opening the handle, so the AES-GCM open is never an oracle
  // for unauthenticated callers.
  const parsed = parseHandle(handle);
  if (!parsed) reject(401, "handle_invalid");
  const keys = deps.ring.byKid.get(parsed.kid);
  if (!keys) reject(401, "handle_expired");
  const auth = parseAuthorization(req.headers.authorization);
  if (!auth) reject(401, "bad_signature");
  if (!(await verifySignature(await secretBytes(keys, handle), auth, req.body))) reject(401, "bad_signature");
  const now = deps.now();
  if (!withinSkew(auth.ts, now)) reject(401, "clock_skew", { serverTime: now });
  if (!deps.nonces.checkAndAdd(auth.nonce, now)) reject(409, "replayed");

  const opened = await unsealHandle(deps.ring, handle);
  if (!opened.ok) reject(401, opened.code);
  const h = opened.data;
  rec.handle_kind = h.kind;
  rec.env = h.env;
  if (h.iat > now + CLOCK_SKEW_SECONDS) reject(401, "handle_invalid");
  if (now - h.iat > c.maxHandleAgeDays * 86400) reject(401, "handle_expired");
  if (!c.bundles.includes(h.bundle) || !c.envs.includes(h.env)) reject(401, "handle_expired");
  if (await isDenied(deps, h.token)) reject(410, "unregistered");

  const built = buildApnsRequest(h, input, now);
  if (!built.ok) reject(409, built.code);

  await limit(deps, "tok-day", h.token, c.rate.tokenPerDay, 86400, "token");
  if (input.kind === "ring") await limit(deps, "tok-ring", h.token, c.rate.ringPer10Min, 600, "token");
  else await limit(deps, "tok-notice", h.token, c.rate.noticePer10Min, 600, "token");

  const r = built.request;
  const send = async (jwt: string): Promise<TransportResponse> =>
    deps.transport.send({
      host: r.host,
      path: r.path,
      headers: { ...r.headers, authorization: "bearer " + jwt },
      body: r.body,
      timeoutMs: c.apnsTimeoutMs,
    });

  let mapped: MappedResult;
  let res: TransportResponse | null = null;
  try {
    const jwt = await deps.jwt.get(now);
    res = await send(jwt);
    if (res.status === 403 && res.reason === "ExpiredProviderToken") {
      res = await send(await deps.jwt.refreshAfterExpired(jwt, deps.now()));
    }
    mapped = mapApnsResponse(res.status, res.reason);
  } catch {
    mapped = TIMEOUT_RESULT;
  }
  if (res) {
    rec.apns_status = res.status;
    if (res.reason && /^[A-Za-z]{1,40}$/.test(res.reason)) rec.apns_reason = res.reason;
  }
  if (mapped.code !== null) {
    reject(mapped.status, mapped.code, { retryAfter: mapped.retryAfter, scope: mapped.scope });
  }
  return jsonResponse(200, { ok: true, apns_id: res?.apnsId ?? "" });
}

export interface ProbeResult {
  host: string;
  status?: number;
  reason?: string;
  error?: string;
  ms: number;
  /** True when APNs answered at all: APNs speaks only HTTP/2, so any APNs reply proves HTTP/2 works. */
  http2_ok: boolean;
}

/**
 * Connectivity probe: POSTs to /3/device/00 on both APNs hosts with no provider
 * token. `403 MissingProviderToken` proves the host can reach APNs over HTTP/2.
 */
export async function runProbe(transport: ApnsTransport, now: () => number = () => Date.now() / 1000): Promise<ProbeResult[]> {
  const out: ProbeResult[] = [];
  for (const host of [APNS_HOSTS.sandbox, APNS_HOSTS.production]) {
    const t0 = now();
    try {
      const res = await transport.send({
        host,
        path: "/3/device/00",
        headers: { "apns-push-type": "alert", "apns-topic": "probe.invalid" },
        body: "{}",
        timeoutMs: 8000,
      });
      out.push({ host, status: res.status, reason: res.reason, ms: Math.round((now() - t0) * 1000), http2_ok: typeof res.reason === "string" });
    } catch (e) {
      out.push({ host, error: String((e as Error)?.message ?? e).slice(0, 300), ms: Math.round((now() - t0) * 1000), http2_ok: false });
    }
  }
  return out;
}

async function fakeRoutes(req: RelayRequest, deps: Deps): Promise<RelayResponse> {
  const fake = deps.fake!;
  if (req.path === "/_fake/pushes" && req.method === "GET") return jsonResponse(200, { pushes: fake.pushes });
  if (req.path === "/_fake/reset" && req.method === "POST") {
    fake.reset();
    return jsonResponse(200, { ok: true });
  }
  if (req.path === "/_fake/script" && req.method === "POST") {
    const rule = parseScriptRule(requireJsonBody(req));
    if (!rule) reject(400, "bad_request");
    fake.script(rule);
    return jsonResponse(200, { ok: true });
  }
  return errorResponse(404, "not_found");
}

const ROUTES: Record<string, string> = {
  "/v1/info": "GET",
  "/v1/register": "POST",
  "/v1/push": "POST",
  "/v1/probe": "GET",
};

export async function handle(req: RelayRequest, deps: Deps): Promise<RelayResponse> {
  const started = Date.now();
  const rec: Partial<LogRecord> = { method: req.method, route: ROUTES[req.path] ? req.path : "other" };
  let res: RelayResponse;
  try {
    res = await route(req, deps, rec);
  } catch (e) {
    if (e instanceof Reject) res = e.response;
    else {
      rec.code = "internal";
      res = errorResponse(500, "internal");
    }
  }
  if (!rec.code && res.status >= 400) {
    try {
      rec.code = (JSON.parse(res.body) as { error: { code: string } }).error.code;
    } catch {
      rec.code = "unknown";
    }
  }
  deps.log({ ...rec, status: res.status, ms: Date.now() - started } as LogRecord);
  return res;
}

async function route(req: RelayRequest, deps: Deps, rec: Partial<LogRecord>): Promise<RelayResponse> {
  if (deps.fake && deps.config.fakeDebug && req.path.startsWith("/_fake/")) {
    rec.route = "/_fake";
    return fakeRoutes(req, deps);
  }
  const method = ROUTES[req.path];
  if (!method || (req.path === "/v1/probe" && !deps.config.probe)) return errorResponse(404, "not_found");
  if (req.method !== method && !(method === "GET" && req.method === "HEAD")) {
    return errorResponse(405, "method_not_allowed", { allow: method });
  }
  switch (req.path) {
    case "/v1/info":
      return info(deps);
    case "/v1/register":
      return register(req, deps, rec);
    case "/v1/push":
      return push(req, deps, rec);
    case "/v1/probe":
      return jsonResponse(200, { probe: 1, results: await runProbe(deps.transport) });
  }
  return errorResponse(404, "not_found");
}
