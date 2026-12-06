// SPDX-License-Identifier: AGPL-3.0-only
// Prints the RELAY_DENY entry for a device token: `npm run deny-hash -- <token hex>`.
// The relay refuses registrations for that token and answers pushes with 410.

import { denyHash } from "../src/core/api.ts";

const token = process.argv[2] ?? "";
if (!/^(?:[0-9a-fA-F]{2}){32,100}$/.test(token)) {
  console.error("usage: npm run deny-hash -- <device token hex>");
  process.exit(2);
}
console.log((await denyHash(token)).slice(0, 32));
