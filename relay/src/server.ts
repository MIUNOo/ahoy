// SPDX-License-Identifier: AGPL-3.0-only
// Node entry point: `node src/server.ts`. Reads configuration from the environment
// (see README), plus HOST (default 127.0.0.1) and PORT (default 8787).

import { createDeps } from "./core/api.ts";
import { ConfigError, parseConfig } from "./core/config.ts";
import { createNodeServer, Http2Transport, listen } from "./adapters/node.ts";

async function main(): Promise<void> {
  let config;
  try {
    config = parseConfig(process.env);
  } catch (e) {
    console.error(e instanceof ConfigError ? `config error: ${e.message}` : "config error");
    process.exit(2);
  }
  const host = process.env.HOST?.trim() || "127.0.0.1";
  const loopback = host === "127.0.0.1" || host === "::1" || host === "localhost";
  if (config.apnsMode === "fake" && !loopback && process.env.RELAY_ALLOW_FAKE?.trim().toLowerCase() !== "on") {
    // /_fake/pushes lists device tokens; don't expose it beyond this machine by accident.
    console.error("config error: RELAY_APNS=fake on a non-loopback HOST also needs RELAY_ALLOW_FAKE=on");
    process.exit(2);
  }
  const transport = new Http2Transport();
  const deps = await createDeps(config, { transport });
  const server = createNodeServer(deps);
  const port = Number(process.env.PORT?.trim() || "8787");
  const addr = await listen(server, port, host);
  console.log(JSON.stringify({ route: "startup", listening: `${addr.address}:${addr.port}`, apns: config.apnsMode, envs: config.envs, kids: [...config.keys.keys()], current_kid: config.currentKid }));
  if (config.apnsMode === "fake") console.log(JSON.stringify({ route: "startup", note: "FAKE APNs mode: nothing is sent to Apple; /_fake/* debug routes are enabled" }));

  const stop = () => {
    server.close(() => {
      transport.close();
      process.exit(0);
    });
    setTimeout(() => process.exit(0), 5000).unref();
  };
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
}

await main();
