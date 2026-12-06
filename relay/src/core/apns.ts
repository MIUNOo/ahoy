// SPDX-License-Identifier: AGPL-3.0-only
// APNs plumbing that does not depend on a platform: the transport interface, the ES256
// provider-token (JWT) signer with caching, and the APNs → relay response mapping
// (design §4.2).

import { b64url, buf, fromB64any, utf8 } from "./bytes.ts";

export interface TransportRequest {
  host: string;
  path: string;
  headers: Record<string, string>;
  body: string;
  timeoutMs: number;
}

export interface TransportResponse {
  status: number;
  /** The `reason` field of APNs' JSON error body, if any. */
  reason?: string;
  apnsId?: string;
}

/** Thrown by transports for network failures and timeouts. The message must not contain tokens. */
export class TransportError extends Error {
  readonly timeout: boolean;
  constructor(message: string, timeout: boolean) {
    super(message);
    this.name = "TransportError";
    this.timeout = timeout;
  }
}

export interface ApnsTransport {
  send(req: TransportRequest): Promise<TransportResponse>;
}

// ---------------------------------------------------------------------------
// Provider token (JWT, ES256)
// ---------------------------------------------------------------------------

/** Routine refresh age. Apple rejects tokens older than 60 min and throttles refreshes under 20 min. */
export const JWT_REFRESH_SECONDS = 40 * 60;
export const JWT_MIN_REFRESH_SECONDS = 20 * 60;

export interface JwtSource {
  /** A token valid for use now. Refreshes only when the cached one is 40 min old. */
  get(now: number): Promise<string>;
  /**
   * Called after APNs answered 403 ExpiredProviderToken for `failed`. Mints a new token
   * (once: concurrent callers with the same failed token share the result).
   */
  refreshAfterExpired(failed: string, now: number): Promise<string>;
}

export async function importP8(pem: string): Promise<CryptoKey> {
  const body = pem
    .replace(/\\n/g, "\n")
    .replace(/-----BEGIN PRIVATE KEY-----/, "")
    .replace(/-----END PRIVATE KEY-----/, "")
    .replace(/\s+/g, "");
  const der = fromB64any(body);
  if (!der || der.length < 32) throw new Error("APNS_PRIVATE_KEY is not a PEM PKCS#8 key");
  return crypto.subtle.importKey("pkcs8", buf(der), { name: "ECDSA", namedCurve: "P-256" }, false, ["sign"]);
}

export async function signJwt(key: CryptoKey, teamId: string, keyId: string, iat: number): Promise<string> {
  const header = b64url(utf8(JSON.stringify({ alg: "ES256", kid: keyId })));
  const claims = b64url(utf8(JSON.stringify({ iss: teamId, iat })));
  const input = header + "." + claims;
  // WebCrypto ECDSA returns IEEE P1363 (r || s), which is exactly what JWS ES256 wants.
  const sig = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key, buf(utf8(input)));
  return input + "." + b64url(new Uint8Array(sig));
}

export class CachedJwt implements JwtSource {
  private token: string | null = null;
  private iat = 0;
  private pending: Promise<string> | null = null;
  private readonly key: CryptoKey;
  private readonly teamId: string;
  private readonly keyId: string;

  constructor(key: CryptoKey, teamId: string, keyId: string) {
    this.key = key;
    this.teamId = teamId;
    this.keyId = keyId;
  }

  /** Seconds since the cached token was issued, for tests. */
  ageAt(now: number): number {
    return this.token ? now - this.iat : Infinity;
  }

  async get(now: number): Promise<string> {
    if (this.token && now - this.iat < JWT_REFRESH_SECONDS && now >= this.iat) return this.token;
    // Align iat to a 40-minute bucket so separate instances (e.g. several Worker
    // isolates) mint tokens with the same iat instead of a spread of them.
    const bucket = Math.floor(now / JWT_REFRESH_SECONDS) * JWT_REFRESH_SECONDS;
    return this.mint(Math.max(bucket, this.iat));
  }

  async refreshAfterExpired(failed: string, now: number): Promise<string> {
    if (this.pending) return this.pending;
    if (this.token !== failed) return this.get(now);
    return this.mint(now);
  }

  private async mint(iat: number): Promise<string> {
    if (this.pending) return this.pending;
    this.pending = (async () => {
      try {
        const t = await signJwt(this.key, this.teamId, this.keyId, iat);
        this.token = t;
        this.iat = iat;
        return t;
      } finally {
        this.pending = null;
      }
    })();
    return this.pending;
  }
}

// ---------------------------------------------------------------------------
// Response mapping
// ---------------------------------------------------------------------------

export interface MappedResult {
  status: number;
  code: string | null; // null on success
  retryAfter?: number;
  scope?: "token";
}

/**
 * APNs → relay mapping (design §4.2). ExpiredProviderToken is handled by the caller
 * (refresh once, retry once) before it reaches this function; if it still arrives here
 * it maps like any other 403.
 */
export function mapApnsResponse(status: number, reason: string | undefined): MappedResult {
  if (status === 200) return { status: 200, code: null };
  if (status === 410) return { status: 410, code: "unregistered" };
  if (status === 400) {
    if (reason === "BadDeviceToken") return { status: 410, code: "bad_token" };
    if (reason === "DeviceTokenNotForTopic") return { status: 410, code: "token_not_for_topic" };
    return { status: 500, code: "relay_bug" };
  }
  if (status === 403) return { status: 502, code: "relay_misconfigured" };
  if (status === 429) {
    // Provider-token churn is a relay-wide problem, not this device's.
    if (reason === "TooManyProviderTokenUpdates") return { status: 503, code: "apns_unavailable", retryAfter: 60 };
    return { status: 429, code: "rate_limited", retryAfter: 60, scope: "token" };
  }
  if (status === 500 || status === 503) return { status: 503, code: "apns_unavailable", retryAfter: 30 };
  return { status: 500, code: "relay_bug" };
}

export const TIMEOUT_RESULT: MappedResult = { status: 504, code: "apns_timeout" };
