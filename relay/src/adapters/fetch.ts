// SPDX-License-Identifier: AGPL-3.0-only
// Web-standard adapter: Request → core handler → Response. Used by the Cloudflare
// Worker entry and usable on any fetch-style runtime (Deno, Bun, ...).

import { BODY_MAX, errorResponse, handle, type Deps, type RelayResponse } from "../core/api.ts";

/**
 * Reads at most `max + 1` bytes of a body stream, then stops and cancels the stream.
 * The core handler answers 413 for anything longer than `max`, without parsing it.
 */
export async function readCapped(body: ReadableStream<Uint8Array> | null, max: number): Promise<Uint8Array> {
  if (!body) return new Uint8Array(0);
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let n = 0;
  try {
    while (n <= max) {
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
      n += value.length;
    }
  } finally {
    if (n > max) await reader.cancel().catch(() => {});
    else reader.releaseLock();
  }
  const out = new Uint8Array(Math.min(n, max + 1));
  let o = 0;
  for (const c of chunks) {
    const take = Math.min(c.length, out.length - o);
    out.set(c.subarray(0, take), o);
    o += take;
    if (o >= out.length) break;
  }
  return out;
}

export function toResponse(r: RelayResponse, method: string): Response {
  return new Response(method === "HEAD" ? null : r.body, { status: r.status, headers: r.headers });
}

/** Picks the client address from a trusted header. Comma lists use the last entry (the one our proxy added). */
export function ipFromHeader(request: Request, header: string | null): string {
  if (!header) return "unknown";
  const v = request.headers.get(header);
  if (!v) return "unknown";
  const parts = v.split(",");
  return parts[parts.length - 1]!.trim().slice(0, 64) || "unknown";
}

export async function handleFetch(request: Request, deps: Deps, ip: string): Promise<Response> {
  const url = new URL(request.url);
  const declared = request.headers.get("content-length");
  if (declared !== null && /^[0-9]+$/.test(declared) && Number(declared) > BODY_MAX) {
    await request.body?.cancel().catch(() => {});
    return toResponse(errorResponse(413, "payload_too_large"), request.method);
  }
  const body = request.method === "GET" || request.method === "HEAD" ? new Uint8Array(0) : await readCapped(request.body, BODY_MAX);
  const headers: Record<string, string> = {};
  request.headers.forEach((v, k) => {
    headers[k.toLowerCase()] = v;
  });
  const res = await handle({ method: request.method, path: url.pathname, headers, body, ip }, deps);
  return toResponse(res, request.method);
}
