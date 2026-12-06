// SPDX-License-Identifier: AGPL-3.0-only
// testvectors/v1.json must match the code, and each vector must verify independently.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { renderVectors } from "../scripts/vectors.ts";
import { b64url, fromB64url, fromHex, hex, utf8 } from "../src/core/bytes.ts";
import { authorizationHeader, computeSignature, stringToSign } from "../src/core/auth.ts";
import { mapApnsResponse } from "../src/core/apns.ts";
import { deriveKeys, hkdfBytes, HKDF_INFO, buildKeyRing, sha256 } from "../src/core/keys.ts";
import { handlePlaintext, pairingFingerprint, sealHandle, secretBytes, unsealHandle } from "../src/core/handle.ts";
import { parseKeys } from "../src/core/config.ts";
import { json, loadVectors, makeRelay, post, T0 } from "./helpers.ts";

const V = loadVectors();

test("vector file is up to date with the code", async () => {
  const file = readFileSync(new URL("../testvectors/v1.json", import.meta.url), "utf8");
  assert.equal(file, await renderVectors(), "run `npm run vectors` and review the diff");
});

test("vector file is self-describing", () => {
  assert.equal(V.format, "ahoy-relay-testvectors");
  assert.equal(V.version, 1);
  assert.match(V.warning, /PUBLIC TEST KEYS/);
  for (const k of ["encodings", "fields", "algorithms", "relay_env", "keys", "handles", "bad_handles", "signatures", "payloads", "apns_mapping"]) {
    assert.ok(V[k], k);
  }
});

test("HKDF subkeys", async () => {
  for (const k of V.keys) {
    const m = fromHex(k.master_hex)!;
    assert.equal(hex(await hkdfBytes(m, HKDF_INFO.seal)), k.seal_key_hex);
    assert.equal(hex(await hkdfBytes(m, HKDF_INFO.secret)), k.mac_key_hex);
    assert.equal(hex(await hkdfBytes(m, HKDF_INFO.ratelimit)), k.rl_key_hex);
    assert.equal(hex(parseKeys(`${k.kid}:${k.master_b64}`).get(k.kid)!), k.master_hex);
  }
});

test("handles: seal, secret, g, and unseal", async () => {
  const ring = await buildKeyRing(parseKeys(V.relay_env.RELAY_KEYS), V.relay_env.RELAY_CURRENT_KID);
  for (const h of V.handles) {
    const keys = await deriveKeys(h.kid, fromHex(V.keys.find((k: any) => k.kid === h.kid).master_hex)!);
    const data = { token: h.token, kind: h.kind, env: h.env, bundle: h.bundle, iat: h.iat };
    assert.equal(handlePlaintext(data), h.plaintext, h.name);
    assert.equal(await sealHandle(keys, data, fromHex(h.nonce_hex)!), h.handle, h.name);
    const sb = await secretBytes(keys, h.handle);
    assert.equal(b64url(sb), h.secret);
    assert.equal(hex(sb), h.secret_hex);
    assert.equal(await pairingFingerprint(sb), h.g);
    const opened = await unsealHandle(ring, h.handle);
    assert.ok(opened.ok);
    assert.deepEqual(opened.data, data);
  }
});

test("signatures", async () => {
  for (const s of V.signatures) {
    const body = utf8(s.body);
    assert.equal(hex(await sha256(body)), s.body_sha256_hex);
    assert.equal(await stringToSign(s.ts, s.nonce, body), s.string_to_sign);
    assert.equal(s.string_to_sign.split("\n").length, 4);
    const secret = fromB64url(s.secret)!;
    assert.equal(b64url(await computeSignature(secret, s.ts, s.nonce, body)), s.sig);
    assert.equal(await authorizationHeader(secret, Number(s.ts), fromB64url(s.nonce)!, body), s.authorization);
  }
});

test("signature vectors are accepted by the relay", async () => {
  for (const s of V.signatures) {
    const r = await makeRelay();
    r.clock.now = Number(s.ts);
    const res = await post(r, "/v1/push", s.body, { authorization: s.authorization });
    assert.equal(res.status, 200, s.name + " " + res.body);
  }
});

test("bad handles are refused with the listed code", async () => {
  const k2 = V.handles.find((h: any) => h.kid === "k2");
  for (const b of V.bad_handles) {
    const r = await makeRelay();
    // Sign with the secret the relay derives for this exact handle string, where it can.
    const ring = r.deps.ring.byKid.get(b.handle.split(".")[1]);
    const secret = ring ? await secretBytes(ring, b.handle) : fromB64url(k2.secret)!;
    const body = JSON.stringify({ v: 1, handle: b.handle, kind: "ring" });
    const auth = await authorizationHeader(secret, T0, new Uint8Array(16), utf8(body));
    const res = await post(r, "/v1/push", body, { authorization: auth });
    assert.equal(res.status, b.expect.status, b.name);
    assert.equal(json(res).error.code, b.expect.code, b.name);
  }
});

test("payload snapshots", async () => {
  for (const p of V.payloads) {
    const r = await makeRelay();
    r.clock.now = p.now;
    const h = V.handles.find((x: any) => x.name === p.handle_ref);
    const auth = await authorizationHeader(fromB64url(h.secret)!, p.now, utf8(p.name.padEnd(16, "_").slice(0, 16)), utf8(p.request_body));
    const res = await post(r, "/v1/push", p.request_body, { authorization: auth });
    assert.equal(res.status, p.expect.status, p.name);
    if (p.expect.status === 200) {
      const rec = r.deps.fake!.pushes.at(-1)!;
      assert.equal(rec.host, p.expect.apns.host);
      assert.equal("/3/device/" + rec.token, p.expect.apns.path);
      assert.deepEqual(rec.headers, p.expect.apns.headers, p.name);
      assert.equal(rec.raw, p.expect.apns.body, p.name);
      assert.equal(rec.jwt_ok, true);
    } else {
      assert.equal(json(res).error.code, p.expect.code);
    }
  }
});

test("APNs mapping rows", () => {
  for (const m of V.apns_mapping) {
    if (m.apns_status === null) continue;
    const got = mapApnsResponse(m.apns_status, m.apns_reason ?? undefined);
    assert.equal(got.status, m.relay_status);
    assert.equal(got.code, m.relay_code);
    assert.equal(got.retryAfter, m.retry_after);
  }
});
