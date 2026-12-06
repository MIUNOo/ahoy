// SPDX-License-Identifier: AGPL-3.0-only
// Builds the APNs request from fixed templates (design §1.4). The relay never sends
// free text: titles and bodies are loc-keys localised on the phone.
//
//   ring   → voip handle : push-type voip, topic <bundle>.voip, priority 10, expiration now+ttl (30 s default)
//   ring   → alert handle: push-type alert, topic <bundle>, priority 10, expiration now+600,
//                          loc-key PUSH_BODY_RING, time-sensitive, category REPORT
//   notice → alert handle: as above, loc-key/interruption-level from `reason`
//   notice → voip handle : refused (409 wrong_kind)

import type { HandleData } from "./handle.ts";

export type PushKind = "ring" | "notice";
export type NoticeReason = "done" | "waiting" | "missed" | "test";
export type Reason = "ring" | NoticeReason;
export type PushData = Record<string, string | number>;

export const APNS_HOSTS = {
  production: "api.push.apple.com",
  sandbox: "api.sandbox.push.apple.com",
} as const;

export const TTL = {
  ringDefault: 30,
  ringMax: 60,
  noticeDefault: 600,
  noticeMax: 3600,
  alertRing: 600,
} as const;

interface NoticeTemplate {
  locKey: string;
  level: "active" | "time-sensitive";
  category: boolean;
}

export const NOTICE_TEMPLATES: Record<NoticeReason, NoticeTemplate> = {
  done: { locKey: "PUSH_BODY_DONE", level: "active", category: false },
  waiting: { locKey: "PUSH_BODY_WAITING", level: "time-sensitive", category: false },
  missed: { locKey: "PUSH_BODY_MISSED", level: "time-sensitive", category: true },
  test: { locKey: "PUSH_BODY_TEST", level: "active", category: false },
};

const RING_TEMPLATE: NoticeTemplate = { locKey: "PUSH_BODY_RING", level: "time-sensitive", category: true };

export interface PushInput {
  kind: PushKind;
  reason: NoticeReason | null; // null for ring
  collapse: string | null;
  ttl: number | null;
  data: PushData;
}

export interface ApnsRequest {
  host: string;
  path: string;
  /** Lowercase header names. `authorization` is added by the sender, never here. */
  headers: Record<string, string>;
  body: string;
}

export type BuildResult = { ok: true; request: ApnsRequest } | { ok: false; code: "wrong_kind" };

function alertAps(t: NoticeTemplate): Record<string, unknown> {
  const aps: Record<string, unknown> = {
    alert: { "title-loc-key": "PUSH_TITLE", "loc-key": t.locKey },
    sound: "default",
    "interruption-level": t.level,
  };
  if (t.category) aps.category = "REPORT";
  aps["thread-id"] = "ahoy";
  return aps;
}

export function buildApnsRequest(h: HandleData, input: PushInput, now: number): BuildResult {
  const host = APNS_HOSTS[h.env];
  const path = "/3/device/" + h.token;
  if (h.kind === "voip") {
    if (input.kind !== "ring") return { ok: false, code: "wrong_kind" };
    const ttl = input.ttl ?? TTL.ringDefault;
    const body = { s2a: { v: 1, k: "ring", ts: now, d: input.data } };
    return {
      ok: true,
      request: {
        host,
        path,
        headers: {
          "apns-push-type": "voip",
          "apns-topic": h.bundle + ".voip",
          "apns-priority": "10",
          "apns-expiration": String(now + ttl),
        },
        body: JSON.stringify(body),
      },
    };
  }
  let template: NoticeTemplate;
  let s2a: Record<string, unknown>;
  let expiration: number;
  if (input.kind === "ring") {
    template = RING_TEMPLATE;
    s2a = { v: 1, k: "ring", ts: now, d: input.data };
    expiration = now + TTL.alertRing;
  } else {
    const reason = input.reason!;
    template = NOTICE_TEMPLATES[reason];
    s2a = { v: 1, k: "notice", reason, ts: now, d: input.data };
    expiration = now + (input.ttl ?? TTL.noticeDefault);
  }
  const headers: Record<string, string> = {
    "apns-push-type": "alert",
    "apns-topic": h.bundle,
    "apns-priority": "10",
    "apns-expiration": String(expiration),
  };
  if (input.collapse) headers["apns-collapse-id"] = input.collapse;
  return { ok: true, request: { host, path, headers, body: JSON.stringify({ aps: alertAps(template), s2a }) } };
}
