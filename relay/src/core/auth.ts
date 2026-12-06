// SPDX-License-Identifier: AGPL-3.0-only
// Request signatures for POST /v1/push (design §1.1).
//
//   Authorization: S2A1 ts=<unix seconds, decimal>, nonce=<b64url of 16 random bytes>, sig=<b64url of 32 bytes>
//   string_to_sign = "s2a-push-v1\n" + ts + "\n" + nonce + "\n" + hex(sha256(raw body bytes))
//   sig = HMAC-SHA256(key = b64url_decode(secret), msg = utf8(string_to_sign))
//
// ts and nonce enter string_to_sign exactly as they appear in the header. hex is lowercase.

import { b64url, ctEqual, fromB64url, hex, utf8 } from "./bytes.ts";
import { hmac, hmacKey, sha256 } from "./keys.ts";

export const SIG_DOMAIN = "s2a-push-v1";
export const CLOCK_SKEW_SECONDS = 120;

export interface AuthHeader {
  ts: number;
  tsText: string;
  nonce: string;
  sig: Uint8Array;
}

const AUTH_RE = /^S2A1 ts=([0-9]{1,12}), ?nonce=([A-Za-z0-9_-]{22}), ?sig=([A-Za-z0-9_-]{43})$/;

/** Parses the Authorization header. Returns null on any deviation from the format. */
export function parseAuthorization(value: string | undefined): AuthHeader | null {
  if (!value) return null;
  const m = AUTH_RE.exec(value.trim());
  if (!m) return null;
  const nonce = fromB64url(m[2]!);
  const sig = fromB64url(m[3]!);
  if (!nonce || nonce.length !== 16 || !sig || sig.length !== 32) return null;
  return { ts: Number(m[1]), tsText: m[1]!, nonce: m[2]!, sig };
}

export async function stringToSign(tsText: string, nonce: string, body: Uint8Array): Promise<string> {
  return SIG_DOMAIN + "\n" + tsText + "\n" + nonce + "\n" + hex(await sha256(body));
}

export async function computeSignature(secret: Uint8Array, tsText: string, nonce: string, body: Uint8Array): Promise<Uint8Array> {
  const key = await hmacKey(secret);
  return hmac(key, utf8(await stringToSign(tsText, nonce, body)));
}

/** Builds the header value. Used by tests, the smoke script and as a reference for gateway authors. */
export async function authorizationHeader(secret: Uint8Array, ts: number, nonce16: Uint8Array, body: Uint8Array): Promise<string> {
  const nonce = b64url(nonce16);
  const sig = await computeSignature(secret, String(ts), nonce, body);
  return `S2A1 ts=${ts}, nonce=${nonce}, sig=${b64url(sig)}`;
}

export async function verifySignature(secret: Uint8Array, auth: AuthHeader, body: Uint8Array): Promise<boolean> {
  const expected = await computeSignature(secret, auth.tsText, auth.nonce, body);
  return ctEqual(expected, auth.sig);
}

export function withinSkew(ts: number, now: number, skew = CLOCK_SKEW_SECONDS): boolean {
  return Math.abs(now - ts) <= skew;
}
