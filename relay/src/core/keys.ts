// SPDX-License-Identifier: AGPL-3.0-only
// Key derivation (design §1.2). Each master key (one per kid, from RELAY_KEYS) yields
// three independent 32-byte keys through HKDF-SHA256 with an empty salt:
//   seal_key = HKDF(master, info="s2a-seal-v1")       AES-256-GCM, seals handles
//   mac_key  = HKDF(master, info="s2a-secret-v1")     HMAC-SHA256, derives per-handle secrets
//   rl_key   = HKDF(master, info="s2a-ratelimit-v1")  HMAC-SHA256, hashes rate-limit keys

import { buf, utf8 } from "./bytes.ts";

export const HKDF_INFO = {
  seal: "s2a-seal-v1",
  secret: "s2a-secret-v1",
  ratelimit: "s2a-ratelimit-v1",
} as const;

export interface DerivedKeys {
  kid: string;
  sealKey: CryptoKey;
  macKey: CryptoKey;
  rlKey: CryptoKey;
}

export interface KeyRing {
  current: DerivedKeys;
  byKid: Map<string, DerivedKeys>;
}

export async function hkdfBytes(master: Uint8Array, info: string, length = 32): Promise<Uint8Array> {
  const ikm = await crypto.subtle.importKey("raw", buf(master), "HKDF", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits(
    { name: "HKDF", hash: "SHA-256", salt: new Uint8Array(0), info: buf(utf8(info)) },
    ikm,
    length * 8,
  );
  return new Uint8Array(bits);
}

export async function hmacKey(raw: Uint8Array, usages: KeyUsage[] = ["sign"]): Promise<CryptoKey> {
  return crypto.subtle.importKey("raw", buf(raw), { name: "HMAC", hash: "SHA-256" }, false, usages);
}

export async function hmac(key: CryptoKey, msg: Uint8Array): Promise<Uint8Array> {
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, buf(msg)));
}

export async function sha256(msg: Uint8Array): Promise<Uint8Array> {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", buf(msg)));
}

export async function deriveKeys(kid: string, master: Uint8Array): Promise<DerivedKeys> {
  const [seal, mac, rl] = await Promise.all([
    hkdfBytes(master, HKDF_INFO.seal),
    hkdfBytes(master, HKDF_INFO.secret),
    hkdfBytes(master, HKDF_INFO.ratelimit),
  ]);
  return {
    kid,
    sealKey: await crypto.subtle.importKey("raw", buf(seal), "AES-GCM", false, ["encrypt", "decrypt"]),
    macKey: await hmacKey(mac),
    rlKey: await hmacKey(rl),
  };
}

export async function buildKeyRing(keys: Map<string, Uint8Array>, currentKid: string): Promise<KeyRing> {
  const byKid = new Map<string, DerivedKeys>();
  for (const [kid, master] of keys) byKid.set(kid, await deriveKeys(kid, master));
  const current = byKid.get(currentKid);
  if (!current) throw new Error("RELAY_CURRENT_KID is not in RELAY_KEYS");
  return { current, byKid };
}
