# SPDX-License-Identifier: AGPL-3.0-only
"""响铃 + 真推送（2026-12-05，设计 §2.3 / §2.4 / §6.1）：broker 配一个假中继。

假中继是 ``httpx.MockTransport``：记下每个请求（解析成 JSON），按脚本回状态码。所有等待都是
「等条件成立」，不数 sleep 次数。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

import httpx
import pytest
from test_ws_server import FakeServerConn

from voice_gateway import ws_server
from voice_gateway.announcer import AnnouncementDispatcher
from voice_gateway.notifier import BarkNotifier, ReportBroker, WsNotifier
from voice_gateway.push import (
    DeviceRecord,
    Presence,
    PushRinger,
    PushStore,
    RelayClient,
    auth_fingerprint,
)
from voice_gateway.taskclient import PendingAnnouncement
from voice_gateway.ws_server import AppClient, WsConnection

SECRET = base64.urlsafe_b64encode(bytes(range(32))).rstrip(b"=").decode()
RELAY = "https://relay.example"
PHONE = "phone-1234-5678"


class FakeRelay:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.status = 200
        self.code = "x"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        if self.status == 200:
            return httpx.Response(200, json={"ok": True, "apns_id": "id"})
        return httpx.Response(self.status, json={"error": {"code": self.code}})

    def kinds(self) -> list[tuple[str, str]]:
        return [(r["kind"], r["reason"]) for r in self.requests]


class FakeTasks:
    def __init__(self, pending=None) -> None:
        self.pending = pending or []
        self.attempts: list[str] = []
        self.marked: list[str] = []

    async def pending_announcements(self):
        return self.pending

    async def record_announce_attempt(self, task_id):
        self.attempts.append(task_id)

    async def mark_announced(self, task_id, *, status=None):
        self.marked.append(task_id)

    async def claim_announcement(self, task_id, **_kw):
        return True


class Target:
    """一条连接的替身：新 App（有 device_id / presence）或老 App（都没有）。"""

    def __init__(self, *, device_id=None, presence=None, platform="ios", ready=True):
        self.device_id = device_id
        self.presence = presence
        self.platform = platform
        self.can_report = ready
        self.in_call = False
        self.reports: list[tuple[str, str | None]] = []
        self.taken: list[tuple[str, str]] = []
        self.played: list[str] = []

    async def send_report(self, item, *, ring_id=None):
        self.reports.append((item.task_id, ring_id))

    async def send_report_taken(self, task_id, reason):
        self.taken.append((task_id, reason))

    async def play_report(self, item):
        self.played.append(item.task_id)
        return True


class LegacyTarget:
    """老连接：``send_report`` 只收一个参数（和 test_announcer 的替身一样）。"""

    def __init__(self):
        self.can_report = True
        self.reports: list[str] = []
        self.taken: list[tuple[str, str]] = []
        self.played: list[str] = []

    async def send_report(self, item):
        self.reports.append(item.task_id)

    async def send_report_taken(self, task_id, reason):
        self.taken.append((task_id, reason))

    async def play_report(self, item):
        self.played.append(item.task_id)
        return True


def _item(task_id="0123456789ab", status="done"):
    return PendingAnnouncement(
        task_id=task_id,
        status=status,
        announcement="秘密的汇报稿：改了 secret_file.py",
        instruction="秘密的指令",
        agent_session_id="sess-secret",
    )


def _ringer(tmp_path, relay: FakeRelay, *, mode="ring", handles=None, alert_ok=True) -> PushRinger:
    store = PushStore(tmp_path / "devices.json", auth=auth_fingerprint(""))
    if mode is not None:
        store.upsert(
            PHONE,
            DeviceRecord(
                relay=RELAY,
                env="production",
                mode=mode,
                alert_ok=alert_ok,
                handles=handles
                if handles is not None
                else {
                    "voip": {"handle": "h1.k.VOIP", "secret": SECRET},
                    "alert": {"handle": "h1.k.ALERT", "secret": SECRET},
                },
                auth=auth_fingerprint(""),
                registered_at=time.time(),
                last_seen=time.time(),
            ),
        )
    return PushRinger(store, RelayClient(transport=httpx.MockTransport(relay)))


async def _until(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("等超时了")


def _notifier(tasks, targets, broker, push, **kw):
    params = {"timeout": 5.0, "ack_timeout": 5.0}
    params.update(kw)
    return WsNotifier(tasks, lambda: targets, broker, push=push, **params)


def _no_content(relay: FakeRelay) -> None:
    """推给中继的请求里没有任何内容：只有 handle、枚举、不透明 id。"""
    for body in relay.requests:
        raw = json.dumps(body, ensure_ascii=False)
        for secret_text in ("秘密", "secret_file", "sess-secret"):
            assert secret_text not in raw
        assert set(body) <= {"v", "handle", "kind", "reason", "collapse", "ttl", "data"}
        assert set(body["data"]) <= {"t", "r", "g"}


class TestRingRound:
    async def test_mac_ws_and_phone_push_ring_at_the_same_time(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        mac = Target(platform="macos")
        tasks, broker = FakeTasks(), ReportBroker()
        ring = asyncio.create_task(_notifier(tasks, [mac], broker, push).notify(_item()))
        await _until(lambda: mac.reports and relay.requests)
        assert relay.kinds() == [("ring", "ring")]
        assert relay.requests[0]["handle"] == "h1.k.VOIP"
        ring_id = relay.requests[0]["data"]["r"]
        assert ring_id.startswith("0123456789ab.")
        assert mac.reports == [("0123456789ab", None)], "Mac 没报 device_id：帧和以前一样"
        assert broker.accept("0123456789ab", mac)
        assert await ring is True
        assert mac.played == ["0123456789ab"]
        assert tasks.attempts == ["0123456789ab"], "WS + 推送一轮只记一次"
        _no_content(relay)

    async def test_push_woken_phone_attaches_gets_report_and_answers(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        tasks, broker = FakeTasks(), ReportBroker()
        ring = asyncio.create_task(_notifier(tasks, [], broker, push).notify(_item()))
        await _until(lambda: relay.requests)
        ring_id = relay.requests[0]["data"]["r"]

        phone = Target(device_id=PHONE, presence=Presence(fg=False, keep=True))
        assert await broker.attach("0123456789ab", ring_id, phone) is True
        assert phone.reports == [("0123456789ab", ring_id)], "补发 report，手机这才知道标题"
        assert await broker.attach("0123456789ab", ring_id, phone) is True
        assert len(phone.reports) == 1, "重复回执不重发"
        # 接听（hello.open_report → accept_report → accept）。
        assert broker.accept("0123456789ab", phone)
        assert await ring is True
        assert phone.played == ["0123456789ab"]

    async def test_stale_or_wrong_ring_id_is_refused(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        broker = ReportBroker()
        phone = Target(device_id=PHONE)
        assert await broker.attach("0123456789ab", "x", phone) is False
        ring = asyncio.create_task(
            _notifier(FakeTasks(), [], broker, push, timeout=0.2).notify(_item())
        )
        await _until(lambda: relay.requests)
        assert await broker.attach("0123456789ab", "0123456789ab.ffffff", phone) is False
        await ring
        await push.drain()
        assert await broker.attach("0123456789ab", relay.requests[0]["data"]["r"], phone) is False

    async def test_open_report_without_attach_still_wins(self, tmp_path):
        """冷启动直接接听（没来得及发 ringing）：accept 不要求是目标之一。"""
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        broker = ReportBroker()
        ring = asyncio.create_task(_notifier(FakeTasks(), [], broker, push).notify(_item()))
        await _until(lambda: relay.requests)
        phone = Target(device_id=PHONE)
        assert broker.accept("0123456789ab", phone)
        assert await ring is True and phone.played == ["0123456789ab"]

    async def test_mac_decline_does_not_end_the_phone_ring(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        mac = Target(platform="macos")
        broker = ReportBroker()
        ring = asyncio.create_task(
            _notifier(FakeTasks(), [mac], broker, push, timeout=0.3).notify(_item())
        )
        await _until(lambda: mac.reports and relay.requests)
        broker.decline("0123456789ab", mac)
        for _ in range(5):
            await asyncio.sleep(0)
        assert not ring.done(), "手机还在被推送响着，Mac 拒了不算全拒"
        assert await ring is False
        assert mac.taken == [("0123456789ab", "timeout")]
        await push.drain()
        assert relay.kinds() == [("ring", "ring"), ("notice", "missed")]

    async def test_mac_and_attached_phone_both_decline(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        mac = Target(platform="macos")
        broker = ReportBroker()
        ring = asyncio.create_task(_notifier(FakeTasks(), [mac], broker, push).notify(_item()))
        await _until(lambda: mac.reports and relay.requests)
        phone = Target(device_id=PHONE)
        broker.decline("0123456789ab", mac)
        # 推送叫醒的手机没来得及 ringing 就按了拒接（排队的 report_decline）：也算它那一份。
        broker.decline("0123456789ab", phone)
        assert await asyncio.wait_for(ring, 1.0) is False
        await push.drain()
        assert ("notice", "missed") not in relay.kinds(), "拒接不发「未接」"

    async def test_timeout_sends_one_missed_notice(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        tasks, broker = FakeTasks(), ReportBroker()
        notifier = _notifier(tasks, [], broker, push, timeout=0.05)
        assert await notifier.notify(_item()) is False
        await push.drain()
        assert relay.kinds() == [("ring", "ring"), ("notice", "missed")]
        missed = relay.requests[1]
        assert missed["handle"] == "h1.k.ALERT" and missed["collapse"] == "0123456789ab"
        # 第二轮又没人接：不再发第二条「未接」。
        assert await notifier.notify(_item()) is False
        await push.drain()
        assert relay.kinds() == [("ring", "ring"), ("notice", "missed"), ("ring", "ring")]
        assert tasks.attempts == ["0123456789ab", "0123456789ab"]
        _no_content(relay)

    async def test_voip_only_device_gets_no_missed_notice(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(
            tmp_path, relay, handles={"voip": {"handle": "h1.k.VOIP", "secret": SECRET}}
        )
        assert await _notifier(FakeTasks(), [], ReportBroker(), push, timeout=0.05).notify(_item()) is False
        await push.drain()
        assert relay.kinds() == [("ring", "ring")]

    async def test_relay_down_fails_fast(self, tmp_path):
        relay = FakeRelay()
        relay.status, relay.code = 503, "apns_unavailable"
        push = _ringer(tmp_path, relay)
        started = time.monotonic()
        ok = await asyncio.wait_for(
            _notifier(FakeTasks(), [], ReportBroker(), push, timeout=30.0).notify(_item()), 5.0
        )
        assert ok is False
        assert time.monotonic() - started < 5.0

    async def test_410_removes_handle_and_next_connect_gets_reregister(self, tmp_path, monkeypatch):
        relay = FakeRelay()
        relay.status, relay.code = 410, "unregistered"
        push = _ringer(tmp_path, relay)
        assert await _notifier(FakeTasks(), [], ReportBroker(), push).notify(_item()) is False
        record = push.store.get(PHONE)
        assert record.kinds == ["alert"] and record.status == "invalid"

        monkeypatch.setattr(ws_server, "_push", push)
        fake = FakeServerConn()
        conn = WsConnection(fake)
        conn.device_id = PHONE
        client = AppClient(conn, FakeTasks(), ReportBroker())
        await client.push_hello()
        assert fake.text_frames == [{"type": "push_state", "status": "reregister", "kinds": ["alert"]}]


class TestEscalation:
    async def test_missing_ack_escalates_to_push(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        phone = Target(device_id=PHONE, presence=Presence(fg=True, keep=False))
        broker = ReportBroker()
        ring = asyncio.create_task(
            _notifier(FakeTasks(), [phone], broker, push, ack_timeout=0.05, timeout=5.0).notify(_item())
        )
        await _until(lambda: phone.reports)
        ring_id = phone.reports[0][1]
        assert ring_id and ring_id.startswith("0123456789ab.")
        await _until(lambda: relay.requests)
        assert relay.requests[0]["data"]["r"] == ring_id, "升级推送和 WS 铃同一个 ring_id，手机去重"
        broker.decline("0123456789ab", phone)
        assert await asyncio.wait_for(ring, 1.0) is False, "同一台设备的 WS 和推送算一方"

    async def test_ack_in_time_means_no_push(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        phone = Target(device_id=PHONE, presence=Presence(fg=True, keep=False))
        broker = ReportBroker()
        ring = asyncio.create_task(
            _notifier(FakeTasks(), [phone], broker, push, ack_timeout=0.5, timeout=1.0).notify(_item())
        )
        await _until(lambda: phone.reports)
        assert await broker.attach("0123456789ab", phone.reports[0][1], phone) is True
        assert phone.reports == [("0123456789ab", phone.reports[0][1])], "已经是目标，不重发"
        assert await ring is False
        await push.drain()
        assert relay.requests == [], "回执及时到了：不升级，超时也不发「未接」"

    async def test_device_without_record_never_escalates(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay, mode=None)
        phone = Target(device_id=PHONE, presence=Presence(fg=False, keep=False))
        ok = await _notifier(FakeTasks(), [phone], ReportBroker(), push, ack_timeout=0.01, timeout=0.1).notify(
            _item()
        )
        assert ok is False
        assert relay.requests == []
        assert phone.reports and phone.taken == [("0123456789ab", "timeout")], "没登记推送：后台连接照旧 WS 响"


class TestBackwardCompatible:
    async def test_no_devices_is_identical_for_legacy_targets(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay, mode=None)
        legacy = LegacyTarget()
        tasks, broker = FakeTasks(), ReportBroker()
        notifier = _notifier(tasks, [legacy], broker, push, timeout=0.05)
        assert await notifier.ready() is True
        assert await notifier.notify(_item()) is False
        assert legacy.reports == ["0123456789ab"]
        assert legacy.taken == [("0123456789ab", "timeout")]
        assert tasks.attempts == ["0123456789ab"]
        assert relay.requests == []

    async def test_no_devices_and_no_connections_is_not_ready(self, tmp_path):
        push = _ringer(tmp_path, FakeRelay(), mode=None)
        notifier = _notifier(FakeTasks(), [], ReportBroker(), push)
        assert await notifier.ready() is False
        assert await notifier.notify(_item()) is False


class TestBarkAndNotify:
    async def test_bark_is_suppressed_while_a_push_device_is_active(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        bark = BarkNotifier("http://bark.local", "k", push=push)
        assert await bark.ready() is False
        push.store.remove(PHONE)
        assert await bark.ready() is True
        assert await BarkNotifier("http://bark.local", "k").ready() is True

    async def test_notify_only_round_sends_once_and_settles(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay, mode="notify")
        phone = Target(device_id=PHONE, presence=Presence(fg=False, keep=False))
        tasks = FakeTasks([_item(status="needs_confirm")])
        bark_posts = []

        class Bark:
            async def post(self, url, *, json=None, timeout=None):
                bark_posts.append(json)

        dispatcher = AnnouncementDispatcher(
            tasks,
            [
                _notifier(tasks, [phone], ReportBroker(), push),
                BarkNotifier("http://bark.local", "k", client=Bark(), push=push),
            ],
            cooldown=0.0,
        )
        assert await dispatcher.run_once() == 1
        assert relay.kinds() == [("notice", "waiting")]
        assert relay.requests[0]["handle"] == "h1.k.ALERT"
        assert phone.reports == [], "后台、只要通知：不响 WS 铃"
        assert tasks.attempts == [], "只发通知不记响铃尝试（和 Bark 一样）"
        assert await dispatcher.run_once() == 0, "同一条不再发第二遍"
        assert len(relay.requests) == 1
        assert bark_posts == []
        _no_content(relay)

    @pytest.mark.parametrize("status, reason", [("done", "done"), ("failed", "done"), ("needs_plan", "waiting")])
    async def test_notice_reason(self, tmp_path, status, reason):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay, mode="notify")
        assert await _notifier(FakeTasks(), [], ReportBroker(), push).notify(_item(status=status)) is True
        assert relay.kinds() == [("notice", reason)]


class TestAppClientRinging:
    async def test_ringing_frame_attaches_or_answers_stale(self, tmp_path, monkeypatch):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        monkeypatch.setattr(ws_server, "_push", push)
        broker = ReportBroker()
        fake = FakeServerConn()
        conn = WsConnection(fake)
        conn.device_id = PHONE
        client = AppClient(conn, FakeTasks(), broker)

        await client.handle_control({"type": "ringing", "task_id": "0123456789ab", "ring_id": "zz"})
        assert fake.text_frames[-1] == {"type": "report_taken", "task_id": "0123456789ab", "reason": "stale"}

        ring = asyncio.create_task(_notifier(FakeTasks(), [], broker, push, timeout=5).notify(_item()))
        await _until(lambda: relay.requests)
        ring_id = relay.requests[0]["data"]["r"]
        await client.handle_control({"type": "ringing", "task_id": "0123456789ab", "ring_id": ring_id})
        report = fake.text_frames[-1]
        assert report["type"] == "report" and report["ring_id"] == ring_id
        assert report["text"].startswith("秘密的汇报稿"), "标题和稿子只走 WS"
        broker.withdraw("0123456789ab", "seen")
        assert await ring is True
        assert fake.text_frames[-1] == {"type": "report_taken", "task_id": "0123456789ab", "reason": "seen"}


class TestLegacyDeclineSemantics:
    async def test_decline_from_a_reconnected_legacy_connection_still_counts(self, tmp_path):
        """老 App 响铃中重连、从新连接上按「稍后」：和以前一样算全拒（按个数比）。"""
        push = _ringer(tmp_path, FakeRelay(), mode=None)
        old, reconnected = LegacyTarget(), LegacyTarget()
        broker = ReportBroker()
        ring = asyncio.create_task(_notifier(FakeTasks(), [old], broker, push).notify(_item()))
        await _until(lambda: old.reports)
        broker.decline("0123456789ab", reconnected)
        assert await asyncio.wait_for(ring, 1.0) is False
        assert old.taken == [("0123456789ab", "declined")]
