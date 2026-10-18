# SPDX-License-Identifier: AGPL-3.0-only
"""红点「显示过就算读过」在网关这一侧（2026-10-05）。

- App 报 ``viewing {session_id}``：这条连接此刻在前台看着哪个会话。分发器看到有人在看，
  汇报（做完了 / 出错了）先不响铃、不推 Bark；「要你批准」照响；有人在持续通话里时照常
  当场念。
- App 报 ``reports_seen {session_id, upto_seq}``：网关转给 task-server 记成已读；记上了的
  如果还在别的设备上响铃，一并收铃。有人在持续通话里时不转（汇报留给通话里念）。
"""

from __future__ import annotations

import asyncio
import json

from voice_gateway import ws_server
from voice_gateway.announcer import AnnouncementDispatcher
from voice_gateway.notifier import BarkNotifier, ReportBroker, WsNotifier
from voice_gateway.taskclient import PendingAnnouncement, ServerEvent
from voice_gateway.ws_server import AppClient, WsConnection, viewed_now, wakes_dispatcher

from test_announcer import FakeBark, FakeTarget
from test_announcer import FakeTasks as FakeQueue
from test_ws_server import FakeServerConn, FakeTasks


def _item(task_id="t-1", *, status="done", session="s1"):
    return PendingAnnouncement(
        task_id=task_id,
        status=status,
        announcement="干完了。",
        instruction="干活",
        agent_session_id=session,
    )


def _dispatcher(queue, targets, *, viewed, in_call=False, bark=None):
    channels = [WsNotifier(queue, lambda: targets, ReportBroker(), timeout=0.05)]
    if bark is not None:
        channels.append(BarkNotifier("https://bark.example", "key", client=bark))
    return AnnouncementDispatcher(
        queue,
        channels,
        cooldown=120.0,
        preempt=lambda _item: in_call,
        deferred=lambda item: item.agent_session_id in viewed,
    )


class TestDispatcherHoldsWhileSomeoneIsLooking:
    async def test_a_report_for_the_session_on_screen_does_not_ring(self):
        queue, target, bark = FakeQueue([_item()]), FakeTarget(), FakeBark()
        dispatcher = _dispatcher(queue, [target], viewed={"s1"}, bark=bark)

        assert await dispatcher.run_once() == 0
        assert target.reports == []      # 不响铃
        assert bark.posts == []          # 不推 Bark
        assert queue.attempts == []      # 不算一次回拨尝试
        assert queue.claims == []

    async def test_a_report_for_another_session_still_rings(self):
        queue, target = FakeQueue([_item(session="s2")]), FakeTarget()
        dispatcher = _dispatcher(queue, [target], viewed={"s1"})
        await dispatcher.run_once()
        assert target.reports == ["t-1"]

    async def test_an_approval_rings_even_while_looking(self):
        """看过不算处理：「要你批准」照旧叫人。"""
        queue, target = FakeQueue([_item(status="needs_confirm")]), FakeTarget()
        dispatcher = _dispatcher(queue, [target], viewed={"s1"})
        await dispatcher.run_once()
        assert target.reports == ["t-1"]

    async def test_in_a_call_the_report_is_read_out_as_usual(self):
        """通话中的播报不受影响：有人在持续通话里就照常走（ring 里会当场念）。"""
        queue, target = FakeQueue([_item()]), FakeTarget()
        target.in_call = True
        dispatcher = _dispatcher(queue, [target], viewed={"s1"}, in_call=True)
        assert await dispatcher.run_once() == 1
        assert target.played == ["t-1"]

    async def test_once_nobody_is_looking_it_rings(self):
        queue, target = FakeQueue([_item()]), FakeTarget()
        viewed = {"s1"}
        dispatcher = _dispatcher(queue, [target], viewed=viewed)
        await dispatcher.run_once()
        assert target.reports == []
        viewed.clear()                   # App 切后台 / 离开会话页
        await dispatcher.run_once()
        assert target.reports == ["t-1"]


class TestBrokerWithdraw:
    async def test_seeing_it_stops_the_ringing_everywhere_and_skips_bark(self):
        """iPhone 在响，用户在 Mac 的会话页上看到了：所有设备收铃，不转 Bark。"""
        queue = FakeQueue([_item()])
        phone, mac = FakeTarget(), FakeTarget()
        broker = ReportBroker()
        bark = FakeBark()
        dispatcher = AnnouncementDispatcher(
            queue,
            [
                WsNotifier(queue, lambda: [phone, mac], broker, timeout=5),
                BarkNotifier("https://bark.example", "key", client=bark),
            ],
            cooldown=120.0,
        )
        round_ = asyncio.create_task(dispatcher.run_once())
        for _ in range(50):
            if broker.pending("t-1"):
                break
            await asyncio.sleep(0.01)
        assert broker.withdraw("t-1", "seen")
        assert await round_ == 1
        assert phone.taken == [("t-1", "seen")]
        assert mac.taken == [("t-1", "seen")]
        assert phone.played == [] and mac.played == []
        assert bark.posts == []

    def test_withdrawing_nothing_is_harmless(self):
        assert not ReportBroker().withdraw("t-1", "seen")


def _app(tasks, *, broker=None, hub=None) -> tuple[FakeServerConn, AppClient]:
    fake = FakeServerConn()
    return fake, AppClient(WsConnection(fake), tasks, broker=broker or ReportBroker(), hub=hub)


class SeenTasks(FakeTasks):
    def __init__(self, marked=None) -> None:
        super().__init__()
        self.seen_calls: list[tuple[str, int]] = []
        self._marked = list(marked or [])

    async def mark_reports_seen(self, agent_session_id, upto_seq):
        self.seen_calls.append((agent_session_id, upto_seq))
        return list(self._marked)


class FakeHub:
    def __init__(self) -> None:
        self.clients: set = set()


class TestAppClientFrames:
    async def test_viewing_is_remembered_and_pokes_the_dispatcher(self, monkeypatch):
        pokes: list[int] = []
        monkeypatch.setattr(ws_server, "poke_dispatcher", lambda: pokes.append(1))
        _, client = _app(SeenTasks())

        await client.handle_control({"type": "viewing", "session_id": "s1"})
        assert client.viewing_session_id == "s1"
        await client.handle_control({"type": "viewing", "session_id": "s1"})
        assert len(pokes) == 1, "没变就不戳"
        await client.handle_control({"type": "viewing", "session_id": None})
        assert client.viewing_session_id is None
        assert len(pokes) == 2

    def test_viewed_now(self):
        class C:
            viewing_session_id = "s1"

        assert viewed_now([C()], "s1")
        assert not viewed_now([C()], "s2")
        assert not viewed_now([C()], None)

    async def test_reports_seen_goes_to_the_task_server_and_stops_rings(self):
        broker = ReportBroker()
        tasks = SeenTasks(marked=["t-1"])
        hub = FakeHub()
        _, client = _app(tasks, broker=broker, hub=hub)
        hub.clients.add(client)
        other = FakeTarget()
        ringing = asyncio.create_task(broker.ring(_item(), [other], timeout=5))
        await asyncio.sleep(0.01)

        await client.handle_control({"type": "reports_seen", "session_id": "s1", "upto_seq": 42})

        assert tasks.seen_calls == [("s1", 42)]
        assert await ringing is True
        assert other.taken == [("t-1", "seen")]

    async def test_not_forwarded_while_someone_is_in_a_call(self):
        """通话中的汇报留给通话里念：这时候记成已读，分发器就看不到它了。"""
        tasks = SeenTasks(marked=["t-1"])
        hub = FakeHub()
        _, mac = _app(tasks, hub=hub)
        _, phone = _app(tasks, hub=hub)
        phone.on_report = lambda *a, **k: None
        phone.call_probe = lambda: True
        hub.clients.update({mac, phone})

        await mac.handle_control({"type": "reports_seen", "session_id": "s1", "upto_seq": 42})
        assert tasks.seen_calls == []

    async def test_a_malformed_frame_says_so(self):
        tasks = SeenTasks()
        fake, client = _app(tasks)
        await client.handle_control({"type": "reports_seen", "session_id": "s1"})
        assert tasks.seen_calls == []
        assert fake.text_frames[-1]["type"] == "error"

    def test_the_two_frames_are_control_frames(self):
        assert {"viewing", "reports_seen"} <= ws_server.CONTROL_TYPES


class TestWakesDispatcher:
    def test_a_report_read_on_screen_does_not_wake_the_dispatcher(self):
        fresh = ServerEvent(seq=1, type="task", data={"status": "done", "announced": False})
        read = ServerEvent(seq=2, type="task", data={"status": "done", "announced": True})
        assert wakes_dispatcher(fresh)
        assert not wakes_dispatcher(read)


def test_frames_are_json_round_trippable():
    # 协议表里登记的两帧长这样（App 的 ClientFrame 单测钉着同一形状）。
    assert json.loads('{"type":"viewing","session_id":null}')["session_id"] is None
    assert json.loads('{"type":"reports_seen","session_id":"s1","upto_seq":7}')["upto_seq"] == 7
