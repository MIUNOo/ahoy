// SPDX-License-Identifier: AGPL-3.0-only
// Sealed handles and per-handle secrets (design §1.2).
//
//   handle    = "h1." + kid + "." + b64url(nonce12 || AES-256-GCM(seal_key, nonce12, plaintext, aad))
//   aad       = "s2a-handle-v1|" + kid
//   plaintext = {"t":"<token hex, lowercase>","k":"v"|"a","e":"s"|"p","b":"<bundle>","i":<iat>}
//               (compact JSON, keys in exactly this order)
//   secret    = HMAC-SHA256(mac_key[kid], utf8(handle))       (32 bytes; sent as b64url)
//   g         = b64url(HMAC-SHA256(secret, "s2a-ring-g"))[:11] (pairing fingerprint, §1.4)
//
// The relay stores nothing: it opens the handle and recomputes the secret on every push.

import { b64url, buf, concat, fromB64url, fromUtf8, utf8 } from "./bytes.ts";
import { hmac, hmacKey, type DerivedKeys, type KeyRing } from "./keys.ts";

export type HandleKind = "voip" | "alert";
export type ApnsEnv = "sandbox" | "production";

export interface HandleData {
  token: string; // lowercase hex
  kind: HandleKind;
  env: ApnsEnv;
  bundle: string;
  iat: number; // unix seconds
}

export const HANDLE_PREFIX = "h1.";
export const HANDLE_MAX_LEN = 512;
export const KID_RE = /^[A-Za-z0-9]{1,16}$/;
export const TOKEN_RE = /^(?:[0-9a-fA-F]{2}){32,100}$/;
export const BUNDLE_RE = /^[A-Za-z0-9][A-Za-z0-9.-]{0,154}$/;

export function handleAad(kid: string): string {
  return "s2a-handle-v1|" + kid;
}

export function handlePlaintext(d: HandleData): string {
  return (
    '{"t":' + JSON.stringify(d.token) +
    ',"k":' + JSON.stringify(d.kind === "voip" ? "v" : "a") +
    ',"e":' + JSON.stringify(d.env === "sandbox" ? "s" : "p") +
    ',"b":' + JSON.stringify(d.bundle) +
    ',"i":' + String(d.iat) + "}"
  );
}

export async function sealHandle(keys: DerivedKeys, d: HandleData, nonce12: Uint8Array): Promise<string> {
  if (nonce12.length !== 12) throw new Error("nonce must be 12 bytes");
  const ct = await crypto.subtle.encrypt(
    { name: "AES-GCM", iv: buf(nonce12), additionalData: buf(utf8(handleAad(keys.kid))), tagLength: 128 },
    keys.sealKey,
    buf(utf8(handlePlaintext(d))),
  );
  return HANDLE_PREFIX + keys.kid + "." + b64url(concat(nonce12, new Uint8Array(ct)));
}

export interface ParsedHandle {
  kid: string;
  blob: Uint8Array;
}

/** Syntax check only. Returns null when the string cannot be a v1 handle. */
export function parseHandle(handle: string): ParsedHandle | null {
  if (handle.length > HANDLE_MAX_LEN || !handle.startsWith(HANDLE_PREFIX)) return null;
  const rest = handle.slice(HANDLE_PREFIX.length);
  const dot = rest.indexOf(".");
  if (dot < 0) return null;
  const kid = rest.slice(0, dot);
  if (!KID_RE.test(kid)) return null;
  const blob = fromB64url(rest.slice(dot + 1));
  // 12-byte nonce + at least 1 byte of ciphertext + 16-byte tag.
  if (!blob || blob.length < 12 + 1 + 16) return null;
  return { kid, blob };
}

export type UnsealResult =
  | { ok: true; data: HandleData; keys: DerivedKeys }
  | { ok: false; code: "handle_invalid" | "handle_expired" };

/** Opens a handle. Does not check age or allowlists; the API layer does that. */
export async function unsealHandle(ring: KeyRing, handle: string): Promise<UnsealResult> {
  const p = parseHandle(handle);
  if (!p) return { ok: false, code: "handle_invalid" };
  const keys = ring.byKid.get(p.kid);
  // A well-formed handle under a kid we no longer hold was issued by a retired key.
  if (!keys) return { ok: false, code: "handle_expired" };
  let pt: Uint8Array;
  try {
    pt = new Uint8Array(
      await crypto.subtle.decrypt(
        { name: "AES-GCM", iv: buf(p.blob.subarray(0, 12)), additionalData: buf(utf8(handleAad(p.kid))), tagLength: 128 },
        keys.sealKey,
        buf(p.blob.subarray(12)),
      ),
    );
  } catch {
    return { ok: false, code: "handle_invalid" };
  }
  let o: unknown;
  try {
    o = JSON.parse(fromUtf8(pt));
  } catch {
    return { ok: false, code: "handle_invalid" };
  }
  if (typeof o !== "object" || o === null || Array.isArray(o)) return { ok: false, code: "handle_invalid" };
  const r = o as Record<string, unknown>;
  if (
    typeof r.t !== "string" || !TOKEN_RE.test(r.t) ||
    (r.k !== "v" && r.k !== "a") ||
    (r.e !== "s" && r.e !== "p") ||
    typeof r.b !== "string" || !BUNDLE_RE.test(r.b) ||
    typeof r.i !== "number" || !Number.isSafeInteger(r.i) || r.i < 0
  ) {
    return { ok: false, code: "handle_invalid" };
  }
  return {
    ok: true,
    keys,
    data: {
      token: r.t.toLowerCase(),
      kind: r.k === "v" ? "voip" : "alert",
      env: r.e === "s" ? "sandbox" : "production",
      bundle: r.b,
      iat: r.i,
    },
  };
}

/** The per-handle secret as raw bytes. Callers must have checked the kid exists. */
export async function secretBytes(keys: DerivedKeys, handle: string): Promise<Uint8Array> {
  return hmac(keys.macKey, utf8(handle));
}

export async function secretFor(keys: DerivedKeys, handle: string): Promise<string> {
  return b64url(await secretBytes(keys, handle));
}

/** Pairing fingerprint `g` (design §1.4). Computed by the gateway and the phone, not by the relay. */
export async function pairingFingerprint(secret: Uint8Array): Promise<string> {
  const k = await hmacKey(secret);
  return b64url(await hmac(k, utf8("s2a-ring-g"))).slice(0, 11);
}
