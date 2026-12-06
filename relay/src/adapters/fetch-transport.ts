// SPDX-License-Identifier: AGPL-3.0-only
// APNs transport over the Web `fetch()` API (Cloudflare Workers, Deno, ...).
//
// APNs only speaks HTTP/2. Whether a runtime's outbound fetch negotiates HTTP/2 with
// api.push.apple.com is a property of the runtime, not of this code: run the probe
// (README, "Probe") before relying on it.

import { TransportError, type ApnsTransport, type TransportRequest, type TransportResponse } from "../core/apns.ts";

export type FetchFn = (input: string, init: RequestInit) => Promise<Response>;

export class FetchTransport implements ApnsTransport {
  private readonly fetchFn: FetchFn;

  constructor(fetchFn?: FetchFn) {
    this.fetchFn = fetchFn ?? ((input, init) => fetch(input, init));
  }

  async send(req: TransportRequest): Promise<TransportResponse> {
    let res: Response;
    // An explicit timer rather than AbortSignal.timeout(): some runtimes (Node 22)
    // do not keep the event loop alive for the latter.
    const ctl = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      ctl.abort();
    }, req.timeoutMs);
    try {
      res = await this.fetchFn("https://" + req.host + req.path, {
        method: "POST",
        headers: { ...req.headers, "content-type": "application/json" },
        body: req.body,
        signal: ctl.signal,
      });
    } catch (e) {
      clearTimeout(timer);
      const name = (e as Error)?.name;
      const timeout = timedOut || name === "TimeoutError" || name === "AbortError";
      // Never include the URL: it contains the device token.
      throw new TransportError(timeout ? "timeout" : `fetch failed: ${name ?? "error"}: ${String((e as Error)?.message ?? "").replace(/[0-9a-f]{32,}/gi, "<token>").slice(0, 200)}`, timeout);
    }
    let reason: string | undefined;
    const text = await res.text().catch(() => "");
    clearTimeout(timer);
    if (text) {
      try {
        const o = JSON.parse(text) as { reason?: unknown };
        if (typeof o.reason === "string") reason = o.reason;
      } catch {
        // Not JSON: not from APNs.
      }
    }
    return { status: res.status, reason, apnsId: res.headers.get("apns-id") ?? undefined };
  }
}
