// SPDX-License-Identifier: AGPL-3.0-only
// Fake APNs (RELAY_APNS=fake). Records every request instead of contacting Apple, and
// can be scripted to answer with an error for a given token. Its debug routes
// (/_fake/pushes, /_fake/script, /_fake/reset) exist only in fake mode.
//
// Fake mode generates a throwaway P-256 key at start, so the real JWT signer runs and
// this transport verifies every provider token it receives.

import { buf, fromB64url, fromUtf8, utf8 } from "../core/bytes.ts";
import type { ApnsTransport, TransportRequest, TransportResponse } from "../core/apns.ts";

export interface RecordedPush {
  seq: number;
  at: number;
  host: string;
  env: "sandbox" | "production";
  token: string;
  headers: Record<string, string>; // without authorization
  jwt_ok: boolean;
  body: unknown;
  /** The exact body string sent. */
  raw: string;
}

export interface ScriptRule {
  token: string; // lowercase hex, or "*" for any token
  status: number;
  reason?: string;
  times?: number; // how many requests the rule answers; unlimited if absent
}

export const FAKE_TEAM_ID = "FAKETEAM00";
export const FAKE_KEY_ID = "FAKEKEY000";

export class FakeApns implements ApnsTransport {
  readonly pushes: RecordedPush[] = [];
  private rules: ScriptRule[] = [];
  private seq = 0;
  private readonly publicKey: CryptoKey | null;
  private readonly maxRecords: number;
  private readonly now: () => number;

  constructor(opts: { publicKey?: CryptoKey | null; maxRecords?: number; now?: () => number } = {}) {
    this.publicKey = opts.publicKey ?? null;
    this.maxRecords = opts.maxRecords ?? 1000;
    this.now = opts.now ?? (() => Math.floor(Date.now() / 1000));
  }

  /** Generates the throwaway signing key pair fake mode uses. */
  static async generateKeyPair(): Promise<CryptoKeyPair> {
    return (await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"])) as CryptoKeyPair;
  }

  script(rule: ScriptRule): void {
    this.rules.push({ ...rule, token: rule.token.toLowerCase() });
  }

  reset(): void {
    this.pushes.length = 0;
    this.rules = [];
  }

  async send(req: TransportRequest): Promise<TransportResponse> {
    const token = req.path.replace(/^\/3\/device\//, "").toLowerCase();
    const { authorization, ...headers } = req.headers;
    const jwtOk = await this.verifyJwt(authorization);
    let body: unknown;
    try {
      body = JSON.parse(req.body);
    } catch {
      body = req.body;
    }
    this.pushes.push({
      seq: ++this.seq,
      at: this.now(),
      host: req.host,
      env: req.host.includes("sandbox") ? "sandbox" : "production",
      token,
      headers,
      jwt_ok: jwtOk,
      body,
      raw: req.body,
    });
    if (this.pushes.length > this.maxRecords) this.pushes.shift();

    const i = this.rules.findIndex((r) => r.token === token || r.token === "*");
    if (i >= 0) {
      const r = this.rules[i]!;
      if (r.times !== undefined && --r.times <= 0) this.rules.splice(i, 1);
      if (r.status === -1) throw new Error("scripted network failure");
      return { status: r.status, reason: r.reason };
    }
    if (this.publicKey && !jwtOk) return { status: 403, reason: "InvalidProviderToken" };
    return { status: 200, apnsId: crypto.randomUUID().toUpperCase() };
  }

  private async verifyJwt(authorization: string | undefined): Promise<boolean> {
    if (!this.publicKey || !authorization?.startsWith("bearer ")) return false;
    const parts = authorization.slice(7).split(".");
    if (parts.length !== 3) return false;
    const sig = fromB64url(parts[2]!);
    if (!sig) return false;
    try {
      const header = JSON.parse(fromUtf8(fromB64url(parts[0]!) ?? new Uint8Array()));
      if (header.alg !== "ES256") return false;
    } catch {
      return false;
    }
    return crypto.subtle.verify(
      { name: "ECDSA", hash: "SHA-256" },
      this.publicKey,
      buf(sig),
      buf(utf8(parts[0] + "." + parts[1])),
    );
  }
}

/** Validates a POST /_fake/script body. */
export function parseScriptRule(o: unknown): ScriptRule | null {
  if (typeof o !== "object" || o === null || Array.isArray(o)) return null;
  const r = o as Record<string, unknown>;
  if (typeof r.token !== "string" || !(r.token === "*" || /^[0-9a-fA-F]{2,200}$/.test(r.token))) return null;
  if (typeof r.status !== "number" || !Number.isInteger(r.status) || !(r.status === -1 || (r.status >= 200 && r.status <= 599))) return null;
  if (r.reason !== undefined && (typeof r.reason !== "string" || r.reason.length > 64)) return null;
  if (r.times !== undefined && (typeof r.times !== "number" || !Number.isInteger(r.times) || r.times < 1)) return null;
  return { token: r.token, status: r.status, reason: r.reason as string | undefined, times: r.times as number | undefined };
}
