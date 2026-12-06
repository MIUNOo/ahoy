# SPDX-License-Identifier: AGPL-3.0-only
"""``ring_plan`` 的矩阵（2026-12-05，设计 §2.2）：哪些连接走 WS、哪些设备走推送。"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from voice_gateway.push import DeviceRecord, Presence, ring_plan

NOW = 10_000.0
VOIP = {"voip": {"handle": "h1.k.V", "secret": "c2VjcmV0LXNlY3JldC0xMjM0NTY"}}
ALERT = {"alert": {"handle": "h1.k.A", "secret": "c2VjcmV0LXNlY3JldC0xMjM0NTY"}}


@dataclass(eq=False)
class Conn:
    name: str
    device_id: str | None = None
    presence: Presence | None = None
    platform: str | None = "ios"
    can_report: bool = True
    in_call: bool = False


def rec(mode="ring", handles=None, alert_ok=True, retry_after=None) -> DeviceRecord:
    return DeviceRecord(
        relay="https://relay.example",
        env="production",
        mode=mode,
        alert_ok=alert_ok,
        handles=dict(VOIP if handles is None else handles),
        auth="x",
        registered_at=0,
        last_seen=NOW,
        retry_after=retry_after,
    )


FG = Presence(fg=True, keep=False)
BG = Presence(fg=False, keep=False)
KEEP = Presence(fg=False, keep=True)


def names(plan):
    return [c.name for c in plan.ws_targets]


def test_no_records_is_exactly_today():
    """没有推送记录：所有能出声的连接都是 WS 目标，顺序不变。"""
    conns = [
        Conn("mac", platform="macos"),
        Conn("old"),
        Conn("bg", device_id="d1", presence=BG),
        Conn("cold", can_report=False),
    ]
    plan = ring_plan(conns, {}, now=NOW)
    assert names(plan) == ["mac", "old", "bg"]
    assert plan.push_ring == [] and plan.push_notice == [] and plan.escalate == []


@pytest.mark.parametrize(
    "conn, ws",
    [
        (Conn("fg", device_id="d1", presence=FG), True),
        (Conn("keep", device_id="d1", presence=KEEP), True),
        (Conn("legacy", device_id="d1", presence=None), True),
        (Conn("call", device_id="d1", presence=BG, in_call=True), True),
        (Conn("mac", device_id="d1", presence=BG, platform="macos"), True),
        (Conn("bg", device_id="d1", presence=BG), False),
        (Conn("cold", device_id="d1", presence=FG, can_report=False), False),
    ],
)
def test_ringable_matrix_with_a_ring_record(conn, ws):
    plan = ring_plan([conn], {"d1": rec()}, now=NOW)
    if ws:
        assert names(plan) == [conn.name]
        assert plan.push_ring == []
        assert plan.escalate == ["d1"], "WS 靠得住也要能在没回执时升级推送"
    else:
        assert names(plan) == []
        assert plan.push_ring == ["d1"]
        assert plan.escalate == []


def test_device_with_no_connection_is_push_rung():
    plan = ring_plan([Conn("mac", platform="macos")], {"d1": rec()}, now=NOW)
    assert names(plan) == ["mac"] and plan.push_ring == ["d1"]


def test_alert_only_ring_needs_permission():
    assert ring_plan([], {"d1": rec(handles=ALERT)}, now=NOW).push_ring == ["d1"]
    plan = ring_plan(
        [Conn("bg", device_id="d1", presence=BG)],
        {"d1": rec(handles=ALERT, alert_ok=False)},
        now=NOW,
    )
    assert plan.push_ring == []
    assert names(plan) == ["bg"], "推不了的记录当没有：后台连接照今天的规矩还是 WS 目标"


def test_notify_mode():
    plan = ring_plan(
        [Conn("bg", device_id="d1", presence=BG)], {"d1": rec(mode="notify", handles=ALERT)}, now=NOW
    )
    assert plan.push_notice == ["d1"] and plan.push_ring == [] and names(plan) == []
    assert plan.notice_only
    # 前台时照常 WS 响（App 自己决定怎么显示），不发通知、不升级。
    fg = ring_plan(
        [Conn("fg", device_id="d1", presence=FG)], {"d1": rec(mode="notify", handles=ALERT)}, now=NOW
    )
    assert names(fg) == ["fg"] and fg.push_notice == [] and fg.escalate == []
    # notify 但只有 voip handle：推不了通知。
    assert ring_plan([], {"d1": rec(mode="notify")}, now=NOW).empty


def test_off_mode_is_no_record():
    plan = ring_plan([Conn("bg", device_id="d1", presence=BG)], {"d1": rec(mode="off")}, now=NOW)
    assert names(plan) == ["bg"] and plan.push_ring == [] and plan.push_notice == []


def test_rate_limited_device_is_skipped():
    plan = ring_plan(
        [Conn("bg", device_id="d1", presence=BG)], {"d1": rec(retry_after=NOW + 30)}, now=NOW
    )
    assert plan.push_ring == [] and names(plan) == ["bg"]
    later = ring_plan([], {"d1": rec(retry_after=NOW - 1)}, now=NOW)
    assert later.push_ring == ["d1"]


def test_mixed_devices():
    conns = [
        Conn("mac", platform="macos"),
        Conn("phone-bg", device_id="p1", presence=BG),
        Conn("phone2-fg", device_id="p2", presence=FG),
        Conn("ipad-bg", device_id="i1", presence=BG),
    ]
    devices = {"p1": rec(), "p2": rec(), "n1": rec(mode="notify", handles=ALERT)}
    plan = ring_plan(conns, devices, now=NOW)
    assert names(plan) == ["mac", "phone2-fg", "ipad-bg"]
    assert plan.push_ring == ["p1"]
    assert plan.escalate == ["p2"]
    assert plan.push_notice == ["n1"]


def test_one_ringable_connection_makes_the_device_ws_only():
    conns = [
        Conn("zombie", device_id="d1", presence=BG),
        Conn("fresh", device_id="d1", presence=FG),
    ]
    plan = ring_plan(conns, {"d1": rec()}, now=NOW)
    assert names(plan) == ["fresh"]
    assert plan.push_ring == [] and plan.escalate == ["d1"]
