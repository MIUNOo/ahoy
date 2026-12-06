// SPDX-License-Identifier: AGPL-3.0-only
// Parses environment variables into a typed config (design §4.2). Error messages name
// the variable but never echo its value.

import { fromB64any } from "./bytes.ts";
import { BUNDLE_RE, KID_RE, type ApnsEnv } from "./handle.ts";

export interface RateConfig {
  ringPer10Min: number;
  noticePer10Min: number;
  tokenPerDay: number;
  ipPushPer10Min: number;
  ipRegisterPerHour: number;
}

export interface Config {
  apnsMode: "live" | "fake";
  apns: { teamId: string; keyId: string; privateKey: string } | null;
  bundles: string[];
  envs: ApnsEnv[];
  keys: Map<string, Uint8Array>;
  currentKid: string;
  maxHandleAgeDays: number;
  reregisterAfterDays: number;
  clientIpHeader: string | null;
  rate: RateConfig;
  /** Lowercase hex prefixes of the deny hash (see denyHash in api.ts). */
  deny: string[];
  probe: boolean;
  fakeDebug: boolean;
  apnsTimeoutMs: number;
  log: boolean;
}

export type Env = Record<string, string | undefined>;

export class ConfigError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ConfigError";
  }
}

export const DEFAULT_BUNDLE = "io.github.miunoo.ahoy";

function str(env: Env, name: string): string | undefined {
  const v = env[name];
  if (v === undefined) return undefined;
  const t = String(v).trim();
  return t === "" ? undefined : t;
}

function int(env: Env, name: string, def: number, min: number, max: number): number {
  const v = str(env, name);
  if (v === undefined) return def;
  if (!/^[0-9]+$/.test(v)) throw new ConfigError(`${name} must be a whole number`);
  const n = Number(v);
  if (n < min || n > max) throw new ConfigError(`${name} must be between ${min} and ${max}`);
  return n;
}

function flag(env: Env, name: string): boolean {
  const v = str(env, name)?.toLowerCase();
  if (v === undefined) return false;
  if (["1", "on", "true", "yes"].includes(v)) return true;
  if (["0", "off", "false", "no"].includes(v)) return false;
  throw new ConfigError(`${name} must be on or off`);
}

function list(env: Env, name: string): string[] {
  const v = str(env, name);
  if (v === undefined) return [];
  return v.split(",").map((s) => s.trim()).filter((s) => s !== "");
}

export function parseKeys(value: string | undefined): Map<string, Uint8Array> {
  if (!value || value.trim() === "") throw new ConfigError("RELAY_KEYS is required");
  const out = new Map<string, Uint8Array>();
  for (const part of value.split(",")) {
    const p = part.trim();
    if (p === "") continue;
    const i = p.indexOf(":");
    if (i < 0) throw new ConfigError("RELAY_KEYS entries must look like kid:base64");
    const kid = p.slice(0, i).trim();
    if (!KID_RE.test(kid)) throw new ConfigError("RELAY_KEYS has an invalid kid (1-16 letters or digits)");
    if (out.has(kid)) throw new ConfigError("RELAY_KEYS has a duplicate kid");
    const key = fromB64any(p.slice(i + 1));
    if (!key || key.length !== 32) throw new ConfigError(`RELAY_KEYS entry ${kid} must decode to exactly 32 bytes`);
    out.set(kid, key);
  }
  if (out.size === 0) throw new ConfigError("RELAY_KEYS is required");
  return out;
}

export function parseConfig(env: Env): Config {
  const mode = (str(env, "RELAY_APNS") ?? "live").toLowerCase();
  if (mode !== "live" && mode !== "fake") throw new ConfigError("RELAY_APNS must be live or fake");

  let apns: Config["apns"] = null;
  if (mode === "live") {
    const teamId = str(env, "APNS_TEAM_ID");
    const keyId = str(env, "APNS_KEY_ID");
    const privateKey = str(env, "APNS_PRIVATE_KEY");
    if (!teamId || !/^[A-Z0-9]{10}$/.test(teamId)) throw new ConfigError("APNS_TEAM_ID is required (10 characters)");
    if (!keyId || !/^[A-Z0-9]{10}$/.test(keyId)) throw new ConfigError("APNS_KEY_ID is required (10 characters)");
    if (!privateKey) throw new ConfigError("APNS_PRIVATE_KEY is required");
    apns = { teamId, keyId, privateKey };
  }

  const bundles = list(env, "RELAY_BUNDLE_IDS");
  if (bundles.length === 0) bundles.push(DEFAULT_BUNDLE);
  for (const b of bundles) if (!BUNDLE_RE.test(b)) throw new ConfigError("RELAY_BUNDLE_IDS has an invalid bundle id");

  const envNames = list(env, "RELAY_ENVS");
  const envs: ApnsEnv[] = envNames.length === 0 ? ["sandbox", "production"] : [];
  for (const e of envNames) {
    if (e !== "sandbox" && e !== "production") throw new ConfigError("RELAY_ENVS may only contain sandbox and production");
    if (!envs.includes(e)) envs.push(e);
  }

  const keys = parseKeys(env.RELAY_KEYS);
  const currentKid = str(env, "RELAY_CURRENT_KID") ?? (keys.size === 1 ? [...keys.keys()][0]! : "");
  if (!keys.has(currentKid)) throw new ConfigError("RELAY_CURRENT_KID must name a kid in RELAY_KEYS");

  const deny = list(env, "RELAY_DENY").map((d) => d.toLowerCase());
  for (const d of deny) if (!/^[0-9a-f]{16,64}$/.test(d)) throw new ConfigError("RELAY_DENY entries must be 16-64 hex characters");

  const header = str(env, "RELAY_CLIENT_IP_HEADER");
  if (header !== undefined && !/^[A-Za-z0-9-]{1,64}$/.test(header)) throw new ConfigError("RELAY_CLIENT_IP_HEADER is not a valid header name");

  const log = str(env, "RELAY_LOG")?.toLowerCase() ?? "on";
  if (log !== "on" && log !== "off") throw new ConfigError("RELAY_LOG must be on or off");

  return {
    apnsMode: mode,
    apns,
    bundles,
    envs,
    keys,
    currentKid,
    maxHandleAgeDays: int(env, "RELAY_MAX_HANDLE_AGE_DAYS", 400, 1, 3650),
    reregisterAfterDays: int(env, "RELAY_REREGISTER_AFTER_DAYS", 30, 1, 365),
    clientIpHeader: header ? header.toLowerCase() : null,
    rate: {
      ringPer10Min: int(env, "RELAY_RATE_RING_PER_10MIN", 6, 1, 100_000),
      noticePer10Min: int(env, "RELAY_RATE_NOTICE_PER_10MIN", 12, 1, 100_000),
      tokenPerDay: int(env, "RELAY_RATE_TOKEN_PER_DAY", 100, 1, 1_000_000),
      ipPushPer10Min: int(env, "RELAY_RATE_IP_PUSH_PER_10MIN", 300, 1, 1_000_000),
      ipRegisterPerHour: int(env, "RELAY_RATE_IP_REGISTER_PER_HOUR", 20, 1, 1_000_000),
    },
    deny,
    probe: flag(env, "RELAY_PROBE"),
    fakeDebug: mode === "fake",
    apnsTimeoutMs: int(env, "RELAY_APNS_TIMEOUT_MS", 5000, 500, 30_000),
    log: log === "on",
  };
}
