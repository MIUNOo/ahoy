# Ahoy! push relay

A small, stateless HTTP service that lets your Mac wake your iPhone through Apple
Push Notifications (APNs) and PushKit. It is the server half of "real push" in Ahoy!;
the full design is in [`docs/2026-12-05-真推送设计.md`](../docs/2026-12-05-真推送设计.md)
(§1.1, §1.2, §1.4 and §4).

## What it is, and what it is not

**It is** a translator between two parties that cannot talk to Apple directly:

- The **iPhone** registers its APNs or PushKit device token with the relay
  (`POST /v1/register`). The relay encrypts the token into a *handle* that only the
  relay can open, derives a per-handle *secret*, and returns both. It stores nothing.
- The phone hands the handle and secret to **your own Mac** (the Ahoy! gateway) over
  the existing paired connection.
- When the Mac needs you, it sends the handle to the relay in a signed request
  (`POST /v1/push`). The relay opens the handle, builds one of a few **fixed**
  notification templates, and sends it to APNs with the app's APNs key.

**It is not**:

- a message service. It cannot carry text from your tasks or conversations. Titles and
  bodies are localisation keys the phone fills in; the only free-form part is a small
  opaque `data` object (at most 6 short keys, 256 bytes) that the gateway uses for a
  task reference, a ring id and a pairing fingerprint;
- a database. There are no accounts, no device list and no logs of tokens. The only
  state is short-lived rate-limit counters and a replay cache, in memory;
- needed for Ahoy! to work. Without it, Ahoy! falls back to what it did before
  (ringing over the open connection, or Bark).

### Privacy statement

> When you turn on calls, your iPhone sends its Apple push token to the Ahoy push
> relay. The relay encrypts it into a handle that only it can open, keeps nothing, and
> gives the handle to your iPhone, which hands it to your own Mac. When your Mac needs
> you, it asks the relay to wake your iPhone. The request contains the handle and an
> opaque reference, never the content of your tasks or conversations. The relay keeps
> short-lived rate-limit counters (keyed by a one-way hash, at most 24 hours) and no
> logs of tokens, handles or IP addresses beyond those counters. You can run your own
> relay.

One more thing the relay does see: for alert notices, the *kind* of notice (task done,
waiting for you, missed call, test), because it picks the matching template.

What the code does to keep that promise:

- Log lines contain only method, route, push kind, handle kind, APNs environment,
  result code, APNs reason and latency. Never a token, handle, secret, `data`, or IP
  address (there is a test for this).
- Rate-limit keys are `HMAC(rl_key, value)`; the raw token or IP is never used as a key.
- Error bodies carry only a code, never input echoes.
- On Cloudflare, Workers Logs (which would store request metadata, including IP
  headers) are switched off in `wrangler.toml`.

## Layout

```
relay/
  src/core/          pure, platform-free logic (WebCrypto only)
    api.ts           the HTTP handler as a pure function
    handle.ts        sealed handles, secrets, pairing fingerprint
    auth.ts          request signatures and the clock window
    keys.ts          HKDF key derivation
    payload.ts       APNs request templates
    apns.ts          transport interface, ES256 provider token, response mapping
    ratelimit.ts     rate limiter interface, in-memory limiter, replay cache
    config.ts        environment parsing
    bytes.ts         base64url, hex, constant-time compare
  src/fake/apns.ts   fake APNs (RELAY_APNS=fake)
  src/adapters/
    node.ts          node:http server + APNs over node:http2
    fetch.ts         Web-standard Request/Response adapter
    fetch-transport.ts  APNs over fetch()
    worker.ts        Cloudflare Workers entry
    probe-worker.ts  standalone APNs reachability probe (Workers)
  src/server.ts      Node entry point
  scripts/           smoke test, key generator, deny-hash, test-vector generator, Node probe
  testvectors/v1.json  protocol test vectors (frozen format)
  test/              node --test suites
  wrangler.toml      Workers template (no ids, routes or secrets)
  wrangler.probe.toml  probe Worker template
  Dockerfile         Node host image
```

No runtime dependencies. Node 22.18 or later runs the TypeScript sources directly
(type stripping), so there is no build step. `typescript` and `@types/node` are dev
dependencies used only for type-checking.

## API reference (v1)

General rules:

- JSON over HTTPS, path prefix `/v1`. `POST` bodies must have
  `Content-Type: application/json` (else `415 unsupported_media_type`) and be at most
  **2048 bytes** (else `413 payload_too_large`; the limit is enforced while reading,
  before any parsing).
- Unknown fields are rejected (`400 bad_request`). For optional fields, `null` means
  "absent".
- Every response carries `S2A-Relay: 1` and `Cache-Control: no-store`.
- Every error has the shape
  `{"error": {"code": "<snake_case>", "retry_after"?: n, "server_time"?: unix, "scope"?: "ip"|"token"}}`.
  When `retry_after` is present, a `Retry-After` header carries the same value.
- Unknown paths: `404 not_found`. Wrong method: `405 method_not_allowed` with `Allow`.

### `GET /v1/info`

No auth. Returns the relay's capabilities:

```json
{"v":1, "bundles":["io.github.miunoo.ahoy"], "envs":["sandbox","production"],
 "kinds":["voip","alert"],
 "limits":{"body_max":2048, "data_max":256, "data_keys":6, "ring_ttl_max":60,
           "notice_ttl_max":3600, "clock_skew":120, "reregister_after":2592000,
           "max_handle_age":34560000, "ring_per_10min":6, "notice_per_10min":12,
           "token_per_day":100}}
```

### `POST /v1/register` (called by the phone, no auth in v1)

```json
{"v":1, "token":"<hex>", "kind":"voip"|"alert", "env":"sandbox"|"production",
 "bundle":"io.github.miunoo.ahoy", "attest":null}
```

- `token`: 64–200 hex characters, even length (stored lowercase).
- `attest`: reserved for App Attest (v2). `null`, absent or a string; ignored.

`200`:

```json
{"handle":"h1.k2.<b64url>", "secret":"<b64url, 43 chars>", "kind":"voip",
 "env":"production", "kid":"k2", "iat":1733390000, "reregister_after":2592000}
```

Errors: `400 bad_request`, `400 bundle_not_allowed`, `400 env_not_allowed`,
`429 rate_limited` (scope `ip`).

### `POST /v1/push` (called by the gateway, signed)

Header:

```
Authorization: S2A1 ts=<unix>, nonce=<b64url of 16 random bytes>, sig=<b64url>
```

```
string_to_sign = "s2a-push-v1\n" + ts + "\n" + nonce + "\n" + hex(sha256(raw body bytes))
sig            = b64url(HMAC-SHA256(key = b64url_decode(secret), msg = string_to_sign))
```

The signature covers the exact bytes sent, so no JSON canonicalisation is needed. Use
a fresh nonce for every request, including retries. `testvectors/v1.json` has worked
examples.

Body:

```json
{"v":1, "handle":"h1.k2.…", "kind":"ring"|"notice",
 "reason":"done"|"waiting"|"missed"|"test",
 "collapse":"task-42", "ttl":30,
 "data":{"t":"<task id>","r":"<ring id>","g":"<pairing fingerprint>"}}
```

| Field | Rules |
|---|---|
| `kind` | `ring` or `notice` |
| `reason` | required for `notice` (`done`, `waiting`, `missed`, `test`); for `ring` absent or `"ring"` |
| `collapse` | optional, ≤ 64 chars of `[A-Za-z0-9._-]`; becomes `apns-collapse-id` (alert handles only) |
| `ttl` | optional integer seconds; ring 1–60 (default 30), notice 1–3600 (default 600) |
| `data` | optional; ≤ 6 keys matching `[a-z]{1,8}`, string or number values, ≤ 256 bytes serialised; passed through as `s2a.d` |

`200 {"ok":true, "apns_id":"…"}` means only that APNs accepted the push.

Errors and what a gateway should do:

| HTTP | code | Meaning / gateway action |
|---|---|---|
| 400 | `bad_request` / `bad_data` | bug in the caller; log, don't retry |
| 401 | `bad_signature` | mark handle invalid → phone re-registers |
| 401 | `clock_skew` (+`server_time`) | retry once with a corrected clock (and a new nonce) |
| 401 | `handle_invalid` / `handle_expired` | mark invalid → phone re-registers |
| 409 | `wrong_kind` | notice sent to a voip handle; bug |
| 409 | `replayed` | nonce already used within the window; bug (re-sign retries) |
| 410 | `unregistered` / `bad_token` / `token_not_for_topic` | delete that handle |
| 413 | `payload_too_large` | bug |
| 415 | `unsupported_media_type` | bug |
| 429 | `rate_limited` (+`Retry-After`, `scope`) | skip that device until then |
| 500 | `relay_bug` | APNs rejected a request the relay built; report it |
| 502 | `relay_misconfigured` | APNs refused the relay's key; circuit-break |
| 503 | `apns_unavailable` (+`Retry-After`) | transient |
| 504 | `apns_timeout` | transient (network error or 5 s timeout) |

Order of checks: per-IP limit → content type → size → JSON and field validation →
handle syntax and kid → **signature** → clock window → replay cache → open the handle
(age, bundle, env, deny list) → kind check → per-token limits → APNs. The handle is only
decrypted after the signature verifies.

APNs → relay mapping:

| APNs | Relay |
|---|---|
| 200 | 200 |
| 410 (any reason) | 410 `unregistered` |
| 400 `BadDeviceToken` | 410 `bad_token` |
| 400 `DeviceTokenNotForTopic` | 410 `token_not_for_topic` |
| other 400 | 500 `relay_bug` |
| 403 `ExpiredProviderToken` | refresh the provider token, retry once; if it happens again, 502 |
| other 403 (e.g. `InvalidProviderToken`) | 502 `relay_misconfigured`, no retry |
| 429 `TooManyRequests` | 429 `rate_limited`, `Retry-After: 60`, scope `token` |
| 429 `TooManyProviderTokenUpdates` | 503 `apns_unavailable`, `Retry-After: 60` |
| 500, 503 | 503 `apns_unavailable`, `Retry-After: 30` |
| other status | 500 `relay_bug` |
| network error / timeout | 504 `apns_timeout` |

### APNs payloads

The relay builds these from fixed templates (design §1.4):

| Push | Handle | APNs |
|---|---|---|
| `ring` | voip | `apns-push-type: voip`, topic `<bundle>.voip`, priority 10, expiration now+ttl; body `{"s2a":{"v":1,"k":"ring","ts":…,"d":{…}}}` |
| `ring` | alert | push-type `alert`, topic `<bundle>`, priority 10, expiration now+600, collapse id if given; `aps.alert` = `PUSH_TITLE` / `PUSH_BODY_RING`, sound default, `time-sensitive`, category `REPORT`, thread `ahoy` |
| `notice` | alert | as above; `done` → `PUSH_BODY_DONE` (active), `waiting` → `PUSH_BODY_WAITING` (time-sensitive), `missed` → `PUSH_BODY_MISSED` (time-sensitive, category `REPORT`), `test` → `PUSH_BODY_TEST` (active); `s2a` = `{"v":1,"k":"notice","reason":…,"ts":…,"d":{…}}` |
| `notice` | voip | refused: `409 wrong_kind` |

Exact snapshots are in `testvectors/v1.json` (`payloads`).

### Handles and secrets

```
seal_key = HKDF-SHA256(master, salt="", info="s2a-seal-v1")
mac_key  = HKDF-SHA256(master, salt="", info="s2a-secret-v1")
rl_key   = HKDF-SHA256(master, salt="", info="s2a-ratelimit-v1")
handle   = "h1." + kid + "." + b64url(nonce12 ‖ AES-256-GCM(seal_key, nonce12, plaintext, aad="s2a-handle-v1|"+kid))
plaintext = {"t":"<token hex>","k":"v"|"a","e":"s"|"p","b":"<bundle>","i":<iat>}
secret   = b64url(HMAC-SHA256(mac_key, handle))
g        = b64url(HMAC-SHA256(secret_bytes, "s2a-ring-g"))[:11]   (computed by gateway and phone)
```

### Replay protection: what it does and does not cover

- `ts` must be within ±120 s of the relay's clock, and each nonce is remembered for
  240 s, **per instance**.
- Covered: replaying a captured request to the same instance; replaying it after
  two minutes anywhere; altering any byte of the body, the timestamp or the nonce.
- Not covered: a captured request replayed within two minutes to a *different*
  instance (another Worker isolate or another container). The result is at most a
  repeat of the same fixed-template push to the same phone, still subject to the
  per-token limits. The design accepts this (§1.1).
- Requests travel over HTTPS, so capturing one needs access to the gateway or the
  TLS path.
- Registration is unauthenticated in v1: anyone who knows a device token could
  register it and send fixed-template pushes to that device within the per-token
  limits. Device tokens are not public, and the relay cannot send free text. App
  Attest (the reserved `attest` field) would close this in v2.

### Rate limits (defaults)

| Scope | Limit | Variable |
|---|---|---|
| per token, ring | 6 / 10 min | `RELAY_RATE_RING_PER_10MIN` |
| per token, notice | 12 / 10 min | `RELAY_RATE_NOTICE_PER_10MIN` |
| per token, all pushes | 100 / day | `RELAY_RATE_TOKEN_PER_DAY` |
| per IP, push | 300 / 10 min | `RELAY_RATE_IP_PUSH_PER_10MIN` |
| per IP, register | 20 / hour | `RELAY_RATE_IP_REGISTER_PER_HOUR` |

Per-token limits count across all handles for the same token. Counters are fixed
windows in memory, per instance (per isolate on Workers). `createLimiter()` in
`src/adapters/worker.ts` is the marked place to plug in a Durable Object for global
limits.

## Configuration

| Variable | Secret? | Default | Meaning |
|---|---|---|---|
| `APNS_TEAM_ID` | yes* | — | Apple Developer Team ID (10 chars). Required when `RELAY_APNS=live`. |
| `APNS_KEY_ID` | yes* | — | Key ID of the APNs auth key (10 chars). |
| `APNS_PRIVATE_KEY` | **yes** | — | The `.p8` file contents (PEM). Literal `\n` sequences are accepted. |
| `RELAY_KEYS` | **yes** | — | `kid:base64(32 bytes)` entries, comma-separated, e.g. `k2:…,k1:…`. Generate with `npm run gen-key -- k1`. |
| `RELAY_CURRENT_KID` | no | the only kid | kid used for new registrations. |
| `RELAY_BUNDLE_IDS` | no | `io.github.miunoo.ahoy` | Allowed app bundle ids, comma-separated. |
| `RELAY_ENVS` | no | `sandbox,production` | Allowed APNs environments. |
| `RELAY_MAX_HANDLE_AGE_DAYS` | no | 400 | Older handles get `401 handle_expired`. |
| `RELAY_REREGISTER_AFTER_DAYS` | no | 30 | Told to the phone at registration. |
| `RELAY_CLIENT_IP_HEADER` | no | socket address (Node), `CF-Connecting-IP` (Workers) | Trusted header with the client IP. For comma lists the last entry is used. Only set it behind a proxy that overwrites it. |
| `RELAY_RATE_*` | no | see above | Rate limits. |
| `RELAY_DENY` | no | empty | Comma-separated hex prefixes (16–64 chars) of token deny hashes (`npm run deny-hash -- <token>`). Denied tokens cannot register; pushes get `410`. |
| `RELAY_APNS` | no | `live` | `live` or `fake`. |
| `RELAY_APNS_TIMEOUT_MS` | no | 5000 | APNs request timeout. |
| `RELAY_PROBE` | no | `off` | `on` enables `GET /v1/probe`. |
| `RELAY_LOG` | no | `on` | `off` silences request logs. |
| `RELAY_ALLOW_FAKE` | no | `off` | Required alongside `RELAY_APNS=fake` on Workers, and on Node when `HOST` is not loopback (fake mode exposes `/_fake/pushes`). |
| `HOST`, `PORT` | no | `127.0.0.1`, `8787` | Node adapter only. |

\* Team and key ids are not very sensitive, but keeping them with the key is simplest.

## Run locally (fake APNs)

Fake mode never contacts Apple. It records every push in memory, generates a
throwaway signing key so the real provider-token code runs (and verifies each token),
and adds three debug routes that exist **only** in fake mode:

- `GET /_fake/pushes` — recorded pushes (host, token, headers, body, `jwt_ok`).
- `POST /_fake/script` — `{"token":"<hex>"|"*", "status":410, "reason":"Unregistered", "times":1}`;
  `status: -1` simulates a network failure.
- `POST /_fake/reset` — clears records and scripts.

```sh
cd relay
npm ci                    # dev dependencies, only needed for type-checking
npm run start:fake        # listens on 127.0.0.1:8787 with a fixed dummy key
# in another terminal:
npm run smoke -- http://127.0.0.1:8787
```

The smoke script registers a voip and an alert token, sends signed pushes, reads
`/_fake/pushes`, scripts a 410 and checks the relay answers `410 unregistered`.

To exercise the Worker build in Cloudflare's local runtime (no login needed):

```sh
npx wrangler@4.171.0 dev --local --var RELAY_APNS:fake --var RELAY_ALLOW_FAKE:on \
  --var RELAY_KEYS:"$(npm run -s gen-key -- k1)"
npm run smoke -- http://127.0.0.1:8787
```

## Tests

```sh
cd relay
npm ci
npm run check             # tsc type-check + all tests
npm test                  # tests only (node --test)
npm run vectors -- --check  # testvectors/v1.json matches the code
```

## Test vectors

`testvectors/v1.json` holds handle sealing, secret, `g`, request signature, payload
and APNs-mapping vectors computed with fixed keys. The gateway (Python) and app
(Swift) test suites consume it. The file explains its own fields, encodings and the
exact string-to-sign. Its format is frozen; `npm run vectors` regenerates it from the
code and the tests fail if it drifts.

**The keys in the vector file (and the all-zero key in `npm run start:fake`) are
public test keys. Never use them in production.**

## Probe: can this host reach APNs over HTTP/2?

APNs only speaks HTTP/2. Node's `http2` does. Whether Cloudflare Workers' outbound
`fetch()` negotiates HTTP/2 with `api.push.apple.com` **has not been verified**; run
the probe before you rely on Workers.

The probe POSTs to `/3/device/00` on the sandbox and production APNs hosts with no
provider token and reports what came back. Reading the result:

- `"status": 403, "reason": "MissingProviderToken"` (`http2_ok: true`) — APNs
  answered, so HTTP/2 works from this host. `"verdict": "apns_reachable"` means both
  hosts answered.
- An `error` field (fetch or connection failure), or a status without an APNs
  `reason` — the host cannot reach APNs over HTTP/2. Use a Node host instead.

### On Cloudflare Workers (standalone probe, no secrets)

```sh
cd relay
npx wrangler@4.171.0 login                       # once, in a browser
npx wrangler@4.171.0 deploy -c wrangler.probe.toml
# wrangler prints the URL, e.g. https://ahoy-apns-probe.<your-subdomain>.workers.dev
curl https://ahoy-apns-probe.<your-subdomain>.workers.dev/
npx wrangler@4.171.0 delete -c wrangler.probe.toml   # remove it afterwards
```

The probe Worker uses a workers.dev URL because it is temporary and needs no domain;
open it from any network that can reach workers.dev. Its outbound path to Apple is the
same as for a Worker on a custom domain.

On a deployed relay you can instead set `RELAY_PROBE = "on"` in `wrangler.toml`,
deploy, `curl https://<your relay host>/v1/probe`, then set it back to `"off"`.

### On a Node host

```sh
npm run probe:node
```

## Deploy to Cloudflare Workers

Prerequisites: the probe says `apns_reachable`; you have an APNs auth key (`.p8`),
its Key ID and your Team ID; your domain's DNS is on Cloudflare.

1. Pick a hostname, e.g. `relay.<your domain>`. Use a **custom domain**, not
   `*.workers.dev`: workers.dev hostnames are often blocked or unreliable from
   mainland China, where many Ahoy! users are, and a custom domain keeps the URL
   stable if you move hosts later.
2. In your local copy of `wrangler.toml`, uncomment `routes` and put your hostname in
   `pattern`. Keep `workers_dev = false`. Do not add `account_id` (wrangler uses your
   login, or `CLOUDFLARE_ACCOUNT_ID` from your shell). Don't commit these edits.
3. Set the secrets (each command prompts for the value):

   ```sh
   npm run -s gen-key -- k1          # copy the output; this is RELAY_KEYS
   npx wrangler@4.171.0 secret put RELAY_KEYS
   npx wrangler@4.171.0 secret put APNS_TEAM_ID
   npx wrangler@4.171.0 secret put APNS_KEY_ID
   npx wrangler@4.171.0 secret put APNS_PRIVATE_KEY < AuthKey_XXXXXXXXXX.p8
   ```

   Keep a copy of `RELAY_KEYS` in your password manager: if it is lost, every phone
   must re-register.
4. Check `RELAY_CURRENT_KID` in `[vars]` matches the kid you generated, then deploy:

   ```sh
   npx wrangler@4.171.0 deploy
   ```

5. Smoke test: `npm run smoke -- https://<your relay host> --info` should print the
   `/v1/info` JSON. Then register from a development build (sandbox) and watch
   `npx wrangler@4.171.0 tail` while the Mac rings.
6. Put the relay URL in the app build (`AHOY_PUSH_RELAY_URL`, design §3.9).

## Deploy to a Node host (Fly.io, a VPS, anything with Docker)

```sh
docker build -t ahoy-relay relay/
docker run -d --restart unless-stopped -p 127.0.0.1:8787:8787 \
  --env-file /etc/ahoy-relay.env ahoy-relay
```

`/etc/ahoy-relay.env` (mode 0600, never in the repo) holds `APNS_TEAM_ID`,
`APNS_KEY_ID`, `APNS_PRIVATE_KEY` (with `\n` for newlines), `RELAY_KEYS`,
`RELAY_CURRENT_KID` and any other settings. Put a TLS-terminating proxy (Caddy,
nginx, or the platform's) in front, and set `RELAY_CLIENT_IP_HEADER` to the header it
sets (e.g. `Fly-Client-IP` on Fly.io, `X-Forwarded-For` behind nginx that appends it).
Without Docker: `HOST=127.0.0.1 PORT=8787 node src/server.ts` on Node 22.18+.

The Node adapter keeps one HTTP/2 session per APNs host and reuses it, opening a new
one after GOAWAY or an error, as Apple recommends.

## Key rotation runbook

Relay master keys (`RELAY_KEYS`):

1. Generate a new key: `npm run gen-key -- k2`.
2. Set `RELAY_KEYS` to `k2:<new>,k1:<old>` and `RELAY_CURRENT_KID=k2`, deploy. New
   registrations use k2; existing k1 handles keep working.
3. Phones re-register on their own within `RELAY_REREGISTER_AFTER_DAYS` (30) of
   their last registration, or sooner on token change.
4. After at least 60 days, remove `k1` from `RELAY_KEYS` and deploy. Remaining k1
   handles get `401 handle_expired`; the gateway marks them invalid and the phone
   re-registers on its next connection.

Emergency (a master key leaked): remove that kid immediately and deploy. Every handle
issued under it stops working at once; phones re-register when they next connect.

APNs auth key (`.p8`): create a new key in the Apple Developer portal, update
`APNS_KEY_ID` and `APNS_PRIVATE_KEY`, deploy, confirm pushes work, then revoke the old
key in the portal. Handles are unaffected.

Blocking one device: `npm run deny-hash -- <token hex>` and add the output to
`RELAY_DENY`.

## Self-hosting (if you build the app yourself)

A relay can only push to apps whose APNs key it holds, so if you build Ahoy! with
your own bundle id and Apple team, run your own relay:

1. Enable Push Notifications (and Time Sensitive Notifications) on your App ID and
   create an APNs auth key in your Apple Developer account.
2. Deploy this relay (Workers or Node, as above) with `RELAY_BUNDLE_IDS` set to your
   bundle id and your own APNs key and `RELAY_KEYS`.
3. In your `Configs/Local.xcconfig` set `AHOY_PUSH = YES` and
   `AHOY_PUSH_RELAY_URL = https:/$()/<your relay host>` (design §3.9).

The Mac gateway needs no relay configuration: the phone tells it which relay issued
its handles. Gateways can restrict relays with `PUSH_RELAY_ALLOWED_HOSTS`.

## Known limits and unverified points

- Workers' outbound HTTP/2 to APNs: unverified until the probe runs.
- Rate limits and the replay cache are per instance.
- Each Worker isolate mints its own APNs provider token. Tokens are aligned to
  40-minute boundaries so isolates use the same `iat`, but whether many concurrent
  tokens for one key trigger APNs `TooManyProviderTokenUpdates` has not been tested
  against Apple. If it does, the relay answers `503` and the gateway retries later;
  the fix would be a single shared token (a Durable Object) or the Node host.

## License

AGPL-3.0-only, like the rest of Ahoy! (see [`LICENSE`](../LICENSE)); every source file
carries `SPDX-License-Identifier: AGPL-3.0-only`. If you run a modified relay as a
network service, the AGPL requires you to offer its source to the people who use it.
Contributions need the [CLA](../CLA.md).
