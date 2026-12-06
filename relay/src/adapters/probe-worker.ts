// SPDX-License-Identifier: AGPL-3.0-only
// Standalone APNs reachability probe for Cloudflare Workers. Needs no secrets and no
// configuration. Deploy it, open its URL once, read the JSON, delete it.
//
// It POSTs to /3/device/00 on the APNs sandbox and production hosts with no provider
// token. APNs speaks only HTTP/2, so an answer of `403 MissingProviderToken` (any
// APNs JSON reason, really) proves outbound fetch from this Worker reaches APNs over
// HTTP/2. A fetch error or a non-APNs answer means it does not.

import { runProbe } from "../core/api.ts";
import { FetchTransport } from "./fetch-transport.ts";

export default {
  async fetch(request: Request): Promise<Response> {
    if (request.method !== "GET") return new Response("method not allowed\n", { status: 405 });
    const results = await runProbe(new FetchTransport());
    const verdict = results.every((r) => r.http2_ok) ? "apns_reachable" : "apns_not_reachable";
    return new Response(JSON.stringify({ probe: 1, verdict, results }, null, 2) + "\n", {
      headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
    });
  },
};
