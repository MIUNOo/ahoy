// SPDX-License-Identifier: AGPL-3.0-only
// Rate limiting (design §4.2). Keys are already one-way hashes (HMAC with rl_key)
// when they reach a limiter; nothing here sees a token or an IP address.

export interface RateDecision {
  ok: boolean;
  /** Seconds until the window resets (only meaningful when !ok). */
  retryAfter: number;
}

/**
 * A counter store. `hit` counts one event for `key` in a fixed window of `windowSeconds`
 * and says whether the count is still within `limit`. Async so that a durable,
 * shared implementation (for example a Cloudflare Durable Object) can stand in.
 */
export interface RateLimiter {
  hit(key: string, limit: number, windowSeconds: number, now: number): Promise<RateDecision>;
}

interface Bucket {
  windowStart: number;
  count: number;
  expires: number;
}

/**
 * In-memory fixed-window limiter, per process or isolate. Bounded: when it holds
 * `maxEntries` keys it drops expired ones, then the oldest. Counters live at most
 * one window (≤ 24 h for the longest default window).
 */
export class MemoryRateLimiter implements RateLimiter {
  private readonly buckets = new Map<string, Bucket>();
  private readonly maxEntries: number;

  constructor(maxEntries = 50_000) {
    this.maxEntries = maxEntries;
  }

  get size(): number {
    return this.buckets.size;
  }

  async hit(key: string, limit: number, windowSeconds: number, now: number): Promise<RateDecision> {
    const windowStart = Math.floor(now / windowSeconds) * windowSeconds;
    const id = windowSeconds + "|" + key;
    let b = this.buckets.get(id);
    if (!b || b.windowStart !== windowStart) {
      if (b) this.buckets.delete(id);
      this.makeRoom(now);
      b = { windowStart, count: 0, expires: windowStart + windowSeconds };
      this.buckets.set(id, b);
    }
    b.count++;
    if (b.count > limit) return { ok: false, retryAfter: Math.max(1, b.expires - now) };
    return { ok: true, retryAfter: 0 };
  }

  private makeRoom(now: number): void {
    if (this.buckets.size < this.maxEntries) return;
    for (const [k, v] of this.buckets) if (v.expires <= now) this.buckets.delete(k);
    while (this.buckets.size >= this.maxEntries) {
      const oldest = this.buckets.keys().next();
      if (oldest.done) break;
      this.buckets.delete(oldest.value);
    }
  }
}

/**
 * Best-effort replay cache for request nonces, per instance (design §1.1). Entries
 * live for twice the clock-skew window. Bounded like the limiter.
 */
export class NonceCache {
  private readonly seen = new Map<string, number>();
  private readonly ttl: number;
  private readonly maxEntries: number;

  constructor(ttlSeconds: number, maxEntries = 100_000) {
    this.ttl = ttlSeconds;
    this.maxEntries = maxEntries;
  }

  /** Returns false if the nonce was already seen within the TTL; records it otherwise. */
  checkAndAdd(nonce: string, now: number): boolean {
    const exp = this.seen.get(nonce);
    if (exp !== undefined && exp > now) return false;
    if (this.seen.size >= this.maxEntries) {
      for (const [k, v] of this.seen) if (v <= now) this.seen.delete(k);
      while (this.seen.size >= this.maxEntries) {
        const oldest = this.seen.keys().next();
        if (oldest.done) break;
        this.seen.delete(oldest.value);
      }
    }
    this.seen.delete(nonce);
    this.seen.set(nonce, now + this.ttl);
    return true;
  }
}
