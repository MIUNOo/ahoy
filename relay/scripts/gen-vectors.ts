// SPDX-License-Identifier: AGPL-3.0-only
// Writes testvectors/v1.json. Run with `npm run vectors`; add `--check` to only compare.
// The file's format is frozen: gateway and app tests consume it.

import { readFileSync, writeFileSync } from "node:fs";
import { renderVectors } from "./vectors.ts";

const path = new URL("../testvectors/v1.json", import.meta.url);
const text = await renderVectors();
if (process.argv.includes("--check")) {
  const current = readFileSync(path, "utf8");
  if (current !== text) {
    console.error("testvectors/v1.json is out of date with the relay code");
    process.exit(1);
  }
  console.log("testvectors/v1.json is up to date");
} else {
  writeFileSync(path, text);
  console.log("wrote testvectors/v1.json");
}
