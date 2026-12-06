// SPDX-License-Identifier: AGPL-3.0-only
// Prints a new random 32-byte master key for RELAY_KEYS, e.g. `npm run gen-key -- k3`.
// The output is a secret: paste it into your secret store, not into a file in the repo.

import { b64std } from "../src/core/bytes.ts";

const kid = process.argv[2] ?? "k1";
if (!/^[A-Za-z0-9]{1,16}$/.test(kid)) {
  console.error("kid must be 1-16 letters or digits");
  process.exit(2);
}
console.log(`${kid}:${b64std(crypto.getRandomValues(new Uint8Array(32)))}`);
