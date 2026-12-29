# SPDX-License-Identifier: AGPL-3.0-only
"""回拨没让用户听到（2026-12-29，国内网络不稳）：「未接」通知要真的发出去，没听完的汇报不许销账。"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace

import httpx
import pytest
from test_push_ring import (
    PHONE,
    RELAY,
    FakeRelay,
    FakeTasks,
    Target,
    _item,
    _notifier,
    _ringer,
    _until,
)
from test_session_report import FakeAsr, SlowTts
from test_ws_server import FakeServerConn

from voice_gateway.notifier import ReportBroker, ReportCutByHangup
from voice_gateway.push import (
    DeviceRecord,
    Presence,
    PushRinger,
    RelayClient,
    pairing_fingerprint,
    parse_register,
)
from voice_gateway.registry import CallContext
from voice_gateway.session import REPORT_CUT, CallSession
from voice_gateway.tts import TtsError
from voice_gateway.ws_server import AppClient, WsConnection

TASK = "0123456789ab"
MISSED = ("notice", "missed")


class FlakyRelay(FakeRelay):
    """前 ``fail`` 条请求连不上（ConnectTimeout），之后正常。"""

    def __init__(self, fail: int) -> None:
        super().__init__()
        self.fail = fail
        self.tries = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.tries += 1
        if self.tries <= self.fail:
            raise httpx.ConnectTimeout("timeout", request=request)
        return super().__call__(request)


def _flaky(tmp_path, relay, *, delays=(0.01,) * 7, cooldown=0.03) -> PushRinger:
    return PushRinger(
        _ringer(tmp_path, relay).store,
        RelayClient(transport=httpx.MockTransport(relay), breaker_cooldown=cooldown),
        missed_retry_delays=delays,
    )


class TestMissedNoticeRetry:
    async def test_no_push_went_out_still_leaves_a_notice(self, tmp_path):
        relay = FlakyRelay(fail=3)
        push = _flaky(tmp_path, relay)
        tasks = FakeTasks([_item()])
        notifier = _notifier(tasks, [], ReportBroker(), push, timeout=0.05)
        assert await notifier.notify(_item()) is False
        await push.drain()
        assert relay.kinds() == [MISSED], "连着三次连不上（熔断也开过）之后补上，只有一条"
        assert tasks.marked == [], "没听到就不销账"

        assert await notifier.notify(_item()) is False
        await push.drain()
        assert relay.kinds().count(MISSED) == 1, "发成过了，下一轮不再发第二条"

    @pytest.mark.parametrize("left", [[], [_item(status="needs_confirm")]])
    async def test_retry_stops_once_heard_or_replaced(self, tmp_path, left):
        relay = FlakyRelay(fail=2)
        push = _flaky(tmp_path, relay)
        assert await _notifier(FakeTasks(left), [], ReportBroker(), push).notify(_item()) is False
        await push.drain()
        assert relay.tries == 2 and relay.kinds() == []

    async def test_retry_stops_when_the_task_rings_again(self, tmp_path):
        relay = FlakyRelay(fail=2)
        push = _flaky(tmp_path, relay, delays=(0.2,))
        tasks, broker = FakeTasks([_item()]), ReportBroker()
        notifier = _notifier(tasks, [], broker, push)
        assert await notifier.notify(_item()) is False
        await _until(lambda: relay.tries == 2)
        ring = asyncio.create_task(notifier.notify(_item()))
        await _until(lambda: relay.kinds() == [("ring", "ring")])
        await asyncio.sleep(0.3)
        assert relay.kinds() == [("ring", "ring")], "正在响，上一轮的「未接」作废"
        phone = Target(device_id=PHONE)
        assert broker.accept(TASK, phone) and await ring is True

    async def test_retries_are_bounded_and_rejections_are_final(self, tmp_path):
        relay = FlakyRelay(fail=99)
        push = _flaky(tmp_path, relay, delays=(0.001, 0.001), cooldown=0)
        push.missed(TASK, "done", [PHONE])
        await push.drain()
        assert relay.tries == 3

        bad = FakeRelay()
        bad.status = 400
        push = _flaky(tmp_path, bad)
        push.missed(TASK, "done", [PHONE])
        await push.drain()
        assert len(bad.requests) == 1

    async def test_declining_leaves_no_notice(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        mac, phone = Target(platform="macos"), Target(device_id=PHONE)
        broker = ReportBroker()
        ring = asyncio.create_task(
            _notifier(FakeTasks(), [mac], broker, push, timeout=0.1).notify(_item())
        )
        await _until(lambda: relay.requests)
        broker.decline(TASK, phone)
        assert await ring is False
        await push.drain()
        assert relay.kinds() == [("ring", "ring")], "手机按了「稍后」、只有 Mac 没接：手机不留「未接」"

    async def test_ws_ring_without_ack_and_a_dead_relay(self, tmp_path):
        relay = FlakyRelay(fail=1)
        push = _flaky(tmp_path, relay)
        phone = Target(device_id=PHONE, presence=Presence(fg=True, keep=False))
        notifier = _notifier(FakeTasks([_item()]), [phone], ReportBroker(), push, ack_timeout=0.01, timeout=0.1)
        assert await notifier.notify(_item()) is False
        await push.drain()
        assert relay.kinds() == [MISSED]


class TestEndedReason:
    async def test_late_ringing_learns_how_the_round_ended(self, tmp_path):
        relay = FakeRelay()
        push = _ringer(tmp_path, relay)
        broker = ReportBroker()

        async def round_(end) -> str:
            before = len(relay.requests)
            ring = asyncio.create_task(_notifier(FakeTasks(), [], broker, push, timeout=0.05).notify(_item()))
            await _until(lambda: len(relay.requests) > before)
            ring_id = relay.requests[before]["data"]["r"]
            end()
            await ring
            await push.drain()
            return ring_id

        timeout = await round_(lambda: None)
        taken = await round_(lambda: broker.accept(TASK, Target()))
        seen = await round_(lambda: broker.withdraw(TASK, "seen"))
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), FakeTasks(), broker)
        for ring_id, ended in ((timeout, "timeout"), (taken, "taken"), (seen, "seen")):
            await client.handle_control({"type": "ringing", "task_id": TASK, "ring_id": ring_id})
            assert fake.text_frames[-1] == {
                "type": "report_taken", "task_id": TASK, "reason": "stale", "ended": ended,
            }


class TestSupersededRecords:
    def _add(self, push: PushRinger, device_id: str, seed: int) -> str:
        secret = base64.urlsafe_b64encode(bytes([seed]) * 32).rstrip(b"=").decode()
        now = 1e12
        push.store.upsert(
            device_id,
            DeviceRecord(
                relay=RELAY, env="production", mode="ring", alert_ok=True,
                handles={"voip": {"handle": f"h.{seed}", "secret": secret}},
                auth=push.store.auth, registered_at=now, last_seen=now,
            ),
        )
        return pairing_fingerprint(secret)

    def _frame(self, **kw) -> dict:
        secret = base64.urlsafe_b64encode(b"\x09" * 32).rstrip(b"=").decode()
        return {
            "relay": RELAY, "env": "production", "mode": "ring", "alert_ok": True,
            "handles": [{"kind": "voip", "handle": "h.9", "secret": secret}], **kw,
        }

    async def test_only_records_the_phone_proves_are_its_own_are_dropped(self, tmp_path):
        push = _ringer(tmp_path, FakeRelay(), mode=None)
        old = self._add(push, "reinstalled-old", 1)
        self._add(push, "second-iphone", 2)
        registration, *_ = parse_register(self._frame(stale_g=[old, "bad", 3]))
        push.register("current-phone", registration, platform="ios", lang="zh")
        assert set(push.devices()) == {"second-iphone", "current-phone"}

    async def test_without_proof_nothing_is_dropped(self, tmp_path):
        push = _ringer(tmp_path, FakeRelay(), mode=None)
        self._add(push, "reinstalled-old", 1)
        for frame in (self._frame(), self._frame(stale_g="x")):
            registration, *_ = parse_register(frame)
            push.register("current-phone", registration, platform="ios", lang="zh")
        assert set(push.devices()) == {"reinstalled-old", "current-phone"}


class WsLike:
    """像 WsTransport：有 ``confirm_alive``，断线时读循环结束。"""

    def __init__(self) -> None:
        self.gone = asyncio.Event()
        self.alive = True
        self.sent = 0

    async def events(self):
        await self.gone.wait()
        return
        yield

    async def send_frame(self, pcm_frame: bytes) -> None:
        self.sent += 1

    async def confirm_alive(self, timeout: float) -> bool:
        return self.alive

    async def hangup(self) -> None:
        self.gone.set()


def _call(conn, *, frames=6, frame_ms=1) -> CallSession:
    session = CallSession(
        conn,
        CallContext(call_uuid="u-1", channel_id="c-1", caller_number="app", direction="inbound"),
        asr=FakeAsr(),
        tts=SlowTts(frames=frames),
        vad=None,
    )
    session.player._frame_ms = frame_ms
    return session


class TestReportIsNotSettledUnlessHeard:
    async def _report(self, session):
        marked: list[bool] = []

        async def mark() -> None:
            marked.append(True)

        return marked, asyncio.create_task(session.report("任务做完了。", mark))

    async def test_heard_to_the_end_is_settled(self):
        marked, task = await self._report(_call(WsLike()))
        assert await task is True and marked == [True]

    async def test_connection_lost_midway_is_not_settled(self):
        conn = WsLike()
        session = _call(conn, frames=500, frame_ms=5)
        run = asyncio.create_task(session.run())
        marked, task = await self._report(session)
        await _until(lambda: conn.sent > 3)
        conn.gone.set()
        assert await asyncio.wait_for(task, 1.0) == REPORT_CUT and marked == []
        assert await session.report("任务做完了。", None) == REPORT_CUT, "断了之后再来的也不念"
        await run

    async def test_half_open_connection_is_not_settled(self):
        """发送都成功、手机其实早没了：ping 没人应，不销账。"""
        conn = WsLike()
        conn.alive = False
        marked, task = await self._report(_call(conn))
        assert await task == REPORT_CUT and marked == []

    async def test_phone_that_could_not_speak_because_it_left_is_not_a_speech_failure(self):
        """手机没开念是因为它断了：按断线处理。算成合成失败的话三次就放弃、销账了。"""

        class DeadTts:
            async def synthesize(self, text):
                raise TtsError("手机 10 秒没开念")
                yield b""

        for alive, outcome in ((True, False), (False, REPORT_CUT)):
            conn = WsLike()
            conn.alive = alive
            session = _call(conn)
            session._tts = DeadTts()
            marked, task = await self._report(session)
            assert await task == outcome and marked == []

    async def test_hanging_up_stops_the_report(self):
        conn = WsLike()
        session = _call(conn, frames=500, frame_ms=5)
        marked, task = await self._report(session)
        await _until(lambda: conn.sent > 3)
        session.cut_report("手机挂断了")
        assert await asyncio.wait_for(task, 1.0) == REPORT_CUT and marked == []
        marked, task = await self._report(_call(conn))
        assert await task is True, "下一条照常念"

    async def test_decline_after_answering_cuts_only_that_report(self):
        cuts: list[str] = []
        playing, release = asyncio.Event(), asyncio.Event()

        class Tracker:
            def cut_report(self, reason):
                cuts.append(reason)
                release.set()

        async def on_report(script, mark, **_):
            playing.set()
            await release.wait()
            return REPORT_CUT

        tasks = FakeTasks()
        client = AppClient(WsConnection(FakeServerConn()), tasks, ReportBroker())
        client.report_tracker, client.on_report = Tracker(), on_report
        item = replace(_item(), agent_session_id=None)
        play = asyncio.create_task(client.play_report(item))
        await playing.wait()
        await client.handle_control({"type": "report_decline", "task_id": "another"})
        assert cuts == []
        await client.handle_control({"type": "report_decline", "task_id": TASK})
        with pytest.raises(ReportCutByHangup):
            await play
        assert len(cuts) == 1 and tasks.marked == []


class TestConfirmAlive:
    async def _conn(self, ping) -> WsConnection:
        fake = FakeServerConn()
        fake.ping = ping
        return WsConnection(fake)

    async def test_pong_or_not(self):
        async def answered():
            future = asyncio.get_running_loop().create_future()
            future.set_result(0.0)
            return future

        async def silent():
            return asyncio.get_running_loop().create_future()

        assert await (await self._conn(answered)).confirm_alive(0.05) is True
        assert await (await self._conn(silent)).confirm_alive(0.05) is False
