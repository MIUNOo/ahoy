// SPDX-License-Identifier: AGPL-3.0-only
// Cloudflare Workers entry (module worker). Configuration comes from env bindings:
// plain settings as [vars] in wrangler.toml, keys as secrets (`wrangler secret put`).
//
// Not verified yet: that Workers' outbound fetch reaches APNs over HTTP/2. Deploy the
// probe first (README, "Probe").

import { createDeps, errorResponse, type Deps } from "../core/api.ts";
import { ConfigError, parseConfig, type Env } from "../core/config.ts";
import { MemoryRateLimiter, type RateLimiter } from "../core/ratelimit.ts";
import { FetchTransport } from "./fetch-transport.ts";
import { handleFetch, ipFromHeader, toResponse } from "./fetch.ts";

export type WorkerEnv = Env;

/**
 * Rate limiter for this isolate. The default counts in memory, so limits apply per
 * isolate, not globally (accepted in the design, §7 item 8).
 *
 * >>> DURABLE OBJECT PLUG-IN POINT <<<
 * To make limits global, add a Durable Object binding (e.g. RATE_LIMITER) in
 * wrangler.toml, implement the RateLimiter interface with a class whose `hit()` calls
 * `env.RATE_LIMITER.get(env.RATE_LIMITER.idFromName(key)).fetch(...)`, and return it
 * here when the binding exists. Keys arrive already hashed (HMAC), so the object never
 * sees a token or an IP address.
 */
export function createLimiter(_env: WorkerEnv): RateLimiter {
  return new MemoryRateLimiter();
}

let depsPromise: Promise<Deps> | null = null;

async function getDeps(env: WorkerEnv): Promise<Deps> {
  if (!depsPromise) {
    depsPromise = (async () => {
      const config = parseConfig(env);
      if (config.apnsMode === "fake" && String(env.RELAY_ALLOW_FAKE ?? "").toLowerCase() !== "on") {
        // Fake mode exposes /_fake/pushes, which lists device tokens. Only allow it
        // where the operator says so explicitly (local `wrangler dev`).
        throw new ConfigError("RELAY_APNS=fake on Workers also needs RELAY_ALLOW_FAKE=on");
      }
      if (!config.clientIpHeader) config.clientIpHeader = "cf-connecting-ip";
      return createDeps(config, { transport: new FetchTransport(), limiter: createLimiter(env) });
    })();
    depsPromise.catch(() => {
      depsPromise = null;
    });
  }
  return depsPromise;
}

/** For tests: forget the cached dependencies. */
export function resetWorkerForTests(): void {
  depsPromise = null;
}

export default {
  async fetch(request: Request, env: WorkerEnv): Promise<Response> {
    let deps: Deps;
    try {
      deps = await getDeps(env);
    } catch (e) {
      // ConfigError messages name the variable, never its value.
      console.log(JSON.stringify({ route: "startup", status: 500, code: "config", error: e instanceof ConfigError ? e.message : "startup failed" }));
      return toResponse(errorResponse(500, "internal"), request.method);
    }
    return handleFetch(request, deps, ipFromHeader(request, deps.config.clientIpHeader));
  },
};
