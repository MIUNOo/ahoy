// SPDX-License-Identifier: AGPL-3.0-only
// The APNs reachability probe for a Node host: `npm run probe:node`.
// POSTs to /3/device/00 on both APNs hosts with no provider token over node:http2.
// `403 MissingProviderToken` means this host reaches APNs over HTTP/2.

import { runProbe } from "../src/core/api.ts";
import { Http2Transport } from "../src/adapters/node.ts";

const t = new Http2Transport();
const results = await runProbe(t);
t.close();
console.log(JSON.stringify({ probe: 1, verdict: results.every((r) => r.http2_ok) ? "apns_reachable" : "apns_not_reachable", results }, null, 2));
