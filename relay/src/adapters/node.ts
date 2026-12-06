// SPDX-License-Identifier: AGPL-3.0-only
// Node adapter: an `http` server in front of the core handler, and an APNs transport
// over `node:http2` (one session per APNs host, reused across requests; a fresh one
// after GOAWAY, error or close). Used for Docker / VM / Fly.io hosting.

import http from "node:http";
import http2 from "node:http2";
import type { AddressInfo } from "node:net";
import { BODY_MAX, errorResponse, handle, type Deps, type RelayResponse } from "../core/api.ts";
import { TransportError, type ApnsTransport, type TransportRequest, type TransportResponse } from "../core/apns.ts";

// ---------------------------------------------------------------------------
// APNs over HTTP/2
// ---------------------------------------------------------------------------

export interface Http2TransportOptions {
  /** Maps an APNs host to the origin to dial. Tests point this at a local h2c server. */
  originFor?: (host: string) => string;
  connectOptions?: http2.SecureClientSessionOptions;
  /** Close a session idle for this long (ms). APNs prefers long-lived connections. */
  idleMs?: number;
}

export class Http2Transport implements ApnsTransport {
  private readonly sessions = new Map<string, http2.ClientHttp2Session>();
  private readonly originFor: (host: string) => string;
  private readonly connectOptions: http2.SecureClientSessionOptions;
  private readonly idleMs: number;
  /** Number of sessions opened so far (for tests and diagnostics). */
  opened = 0;

  constructor(opts: Http2TransportOptions = {}) {
    this.originFor = opts.originFor ?? ((host) => "https://" + host);
    this.connectOptions = opts.connectOptions ?? {};
    this.idleMs = opts.idleMs ?? 55 * 60 * 1000;
  }

  private session(host: string): http2.ClientHttp2Session {
    const existing = this.sessions.get(host);
    if (existing && !existing.closed && !existing.destroyed) return existing;
    const s = http2.connect(this.originFor(host), this.connectOptions);
    this.opened++;
    this.sessions.set(host, s);
    const drop = () => {
      if (this.sessions.get(host) === s) this.sessions.delete(host);
    };
    // After GOAWAY the session finishes in-flight streams but takes no new ones.
    s.on("goaway", drop);
    s.on("close", drop);
    s.on("error", () => {
      drop();
      s.destroy();
    });
    s.setTimeout(this.idleMs, () => s.close());
    s.unref();
    return s;
  }

  send(req: TransportRequest): Promise<TransportResponse> {
    return new Promise((resolve, reject) => {
      let settled = false;
      const fail = (e: TransportError) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        reject(e);
      };
      const timer = setTimeout(() => {
        stream?.close(http2.constants.NGHTTP2_CANCEL);
        fail(new TransportError("timeout", true));
      }, req.timeoutMs);
      let stream: http2.ClientHttp2Stream | undefined;
      try {
        const s = this.session(req.host);
        s.ref();
        stream = s.request({
          ":method": "POST",
          ":path": req.path,
          "content-type": "application/json",
          ...req.headers,
        });
      } catch (e) {
        fail(new TransportError("connect failed: " + ((e as Error)?.name ?? "error"), false));
        return;
      }
      let status = 0;
      let apnsId: string | undefined;
      const chunks: Buffer[] = [];
      stream.on("response", (h) => {
        status = Number(h[":status"]);
        const id = h["apns-id"];
        apnsId = typeof id === "string" ? id : undefined;
      });
      stream.on("data", (c: Buffer) => {
        if (chunks.length < 64) chunks.push(c);
      });
      stream.on("error", (e) => fail(new TransportError("stream error: " + ((e as NodeJS.ErrnoException)?.code ?? e.name), false)));
      stream.on("close", () => {
        this.sessions.get(req.host)?.unref();
        if (settled) return;
        if (!status) {
          fail(new TransportError("stream closed without response", false));
          return;
        }
        settled = true;
        clearTimeout(timer);
        let reason: string | undefined;
        const text = Buffer.concat(chunks).toString("utf8");
        if (text) {
          try {
            const o = JSON.parse(text) as { reason?: unknown };
            if (typeof o.reason === "string") reason = o.reason;
          } catch {
            // Not JSON.
          }
        }
        resolve({ status, reason, apnsId });
      });
      stream.end(req.body);
    });
  }

  close(): void {
    for (const s of this.sessions.values()) s.close();
    this.sessions.clear();
  }
}

// ---------------------------------------------------------------------------
// HTTP server
// ---------------------------------------------------------------------------

export interface NodeServerOptions {
  /** Header carrying the real client address when behind a trusted proxy (lowercase). */
  clientIpHeader?: string | null;
}

function send(res: http.ServerResponse, r: RelayResponse, method: string, close = false): void {
  const headers: Record<string, string> = { ...r.headers };
  if (close) headers.connection = "close";
  res.writeHead(r.status, headers);
  res.end(method === "HEAD" ? undefined : r.body);
}

function clientIp(req: http.IncomingMessage, header: string | null | undefined): string {
  if (header) {
    const v = req.headers[header];
    const s = Array.isArray(v) ? v[v.length - 1] : v;
    if (s) {
      const parts = s.split(",");
      return parts[parts.length - 1]!.trim().slice(0, 64) || "unknown";
    }
    return "unknown";
  }
  return req.socket.remoteAddress ?? "unknown";
}

export function createNodeServer(deps: Deps, opts: NodeServerOptions = {}): http.Server {
  const ipHeader = opts.clientIpHeader ?? deps.config.clientIpHeader;
  const server = http.createServer({ maxHeaderSize: 8192 }, (req, res) => {
    const method = req.method ?? "GET";
    const declared = req.headers["content-length"];
    if (declared !== undefined && /^[0-9]+$/.test(declared) && Number(declared) > BODY_MAX) {
      send(res, errorResponse(413, "payload_too_large"), method, true);
      req.resume();
      return;
    }
    const chunks: Buffer[] = [];
    let n = 0;
    let tooLarge = false;
    req.on("data", (c: Buffer) => {
      if (tooLarge) return;
      n += c.length;
      if (n > BODY_MAX) {
        // Stop buffering; the core answers 413 from the first BODY_MAX + 1 bytes.
        tooLarge = true;
        chunks.push(c);
        finish();
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => finish());
    req.on("error", () => res.destroy());
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      const body = new Uint8Array(Buffer.concat(chunks).subarray(0, BODY_MAX + 1));
      const path = (req.url ?? "/").split("?")[0]!;
      const headers: Record<string, string> = {};
      for (const [k, v] of Object.entries(req.headers)) if (typeof v === "string") headers[k] = v;
      handle({ method, path, headers, body, ip: clientIp(req, ipHeader) }, deps)
        .then((r) => send(res, r, method, tooLarge))
        .catch(() => send(res, errorResponse(500, "internal"), method, true));
    };
  });
  server.requestTimeout = 10_000;
  server.headersTimeout = 5_000;
  server.keepAliveTimeout = 30_000;
  return server;
}

export async function listen(server: http.Server, port: number, host: string): Promise<AddressInfo> {
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, host, () => {
      server.off("error", reject);
      resolve();
    });
  });
  return server.address() as AddressInfo;
}
