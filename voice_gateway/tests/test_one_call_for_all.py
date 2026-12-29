# SPDX-License-Identifier: AGPL-3.0-only
"""一通电话念完所有在等的；按了「稍后」不再响；没接到的下次通话里补念（2026-12-29）。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from test_push_ring import PHONE, FakeRelay, Target, _ringer, _until
from test_ws_server import FakeServerConn

from voice_gateway import ws_server
from voice_gateway.announcer import MAX_BACKLOG_PER_CALL, AnnouncementDispatcher
from voice_gateway.dialog import DialogRouter
from voice_gateway.notifier import BarkNotifier, ReportBroker, ReportSpeechFailed, WsNotifier
from voice_gateway.push import Presence
from voice_gateway.session import REPORT_CUT
from voice_gateway.taskclient import PendingAnnouncement, TaskServerError
from voice_gateway.ws_server import AppClient, WsConnection

FG = Presence(fg=True, keep=False)


def _item(task_id, status="done", text="好了。", attempts=0, declined=False):
    return PendingAnnouncement(
        task_id=task_id, status=status, announcement=text, instruction="", attempts=attempts, declined=declined
    )


class Tasks:
    """记得住状态的 task-server 替身；``old`` = 没有「稍后」接口的老版本。"""

    def __init__(self, *items, old=False):
        self.items = list(items)
        self.old = old
        self.attempts: list[str] = []
        self.marked: list[str] = []

    def _set(self, task_id, **kw):
        self.items = [replace(i, **kw) if i.task_id == task_id else i for i in self.items]

    async def pending_announcements(self):
        return list(self.items)

    async def get_task(self, task_id):
        return next(i for i in self.items if i.task_id == task_id)

    async def record_announce_attempt(self, task_id):
        self.attempts.append(task_id)
        self._set(task_id, attempts=next(i.attempts for i in self.items if i.task_id == task_id) + 1)

    async def record_announce_declined(self, task_id, *, status):
        if self.old:
            raise TaskServerError("404")
        self._set(task_id, declined=True)

    async def mark_announced(self, task_id, *, status=None):
        self.marked.append(task_id)
        self.items = [i for i in self.items if i.task_id != task_id]

    async def claim_announcement(self, task_id, **_kw):
        return True


class Phone(Target):
    """接听后真的销账的手机；``continues`` = 开着「汇报念完接着通话」。"""

    def __init__(self, tasks, *, continues=True, **kw):
        super().__init__(device_id=PHONE, presence=FG, **kw)
        self.tasks, self.continues = tasks, continues

    async def play_report(self, item):
        self.in_call = self.in_call or self.continues
        await self.tasks.mark_announced(item.task_id)
        return await super().play_report(item)


class Desk:
    def __init__(self, tasks, *targets, push=None, timeout=5.0, cooldown=120.0, ack_timeout=5.0, **kw):
        self.tasks, self.targets, self.broker = tasks, list(targets), ReportBroker()
        self.drained = 0
        self.push = push
        self.dispatcher = AnnouncementDispatcher(
            tasks,
            [
                WsNotifier(tasks, lambda: self.targets, self.broker, timeout=timeout, push=push, ack_timeout=ack_timeout),
                BarkNotifier("", ""),  # 没配：不能因为它「还想要」就当还会响
            ],
            cooldown=cooldown,
            preempt=lambda _i: any(t.in_call for t in self.targets),
            on_drained=self._note_drained,
            decision_pause=kw.pop("decision_pause", 0.0),
            **kw,
        )

    async def _note_drained(self):
        self.drained += 1

    async def ring(self, act=None, rings=None):
        """跑一轮；响起来之后做 ``act``。返回这一轮响的是哪条（没响 = None）。"""
        phone = rings or self.targets[0]
        before = len(phone.reports)
        run = asyncio.create_task(self.dispatcher.run_once())
        while not run.done() and len(phone.reports) == before:
            await asyncio.sleep(0.001)
        if act is not None and len(phone.reports) > before:
            act(phone.reports[-1][0])
        await run
        return phone.reports[-1][0] if len(phone.reports) > before else None

    def decline(self, task_id):
        self.broker.decline(task_id, self.targets[0])

    def accept(self, task_id):
        assert self.broker.accept(task_id, self.targets[0])


class TestDeclined:
    @pytest.mark.parametrize("status", ["done", "failed"])
    @pytest.mark.parametrize("old", [False, True])
    async def test_a_declined_report_never_rings_again_and_stays_unread(self, status, old):
        tasks = Tasks(_item("a", status), old=old)
        desk = Desk(tasks, Phone(tasks), cooldown=0.0)
        assert await desk.ring(desk.decline) == "a"
        assert await desk.ring() is None and await desk.ring() is None
        assert tasks.marked == [] and [i.task_id for i in tasks.items] == ["a"]

    async def test_it_survives_a_gateway_restart(self):
        tasks = Tasks(_item("a"))
        first = Desk(tasks, Phone(tasks), cooldown=0.0)
        await first.ring(first.decline)
        assert await Desk(tasks, Phone(tasks), cooldown=0.0).ring() is None

    async def test_a_declined_approval_rings_three_rounds(self):
        tasks = Tasks(_item("a", "needs_confirm"))
        desk = Desk(tasks, Phone(tasks), cooldown=0.0)
        assert [await desk.ring(desk.decline) for _ in range(4)] == ["a", "a", "a", None]

    async def test_a_declined_approval_still_cools_down(self):
        tasks = Tasks(_item("a", "needs_confirm"))
        desk = Desk(tasks, Phone(tasks))
        await desk.ring(desk.decline)
        assert await desk.ring() is None

    async def test_a_later_report_of_the_same_task_rings(self):
        tasks = Tasks(_item("a"))
        desk = Desk(tasks, Phone(tasks))
        await desk.ring(desk.decline)
        for later in (_item("a", "needs_confirm"), _item("a", "done", "第二次好了。")):
            tasks.items = [later]
            assert await desk.ring(desk.decline) == "a"

    async def test_stale_records_do_not_keep_it_ringing(self, tmp_path):
        """同一台手机的老记录：推出去没人回执。拒了就算拒了，而且很快结束。"""
        tasks, relay = Tasks(_item("a")), FakeRelay()
        phone = Phone(tasks)
        phone.device_id = "new-install-0001"
        desk = Desk(tasks, phone, push=_ringer(tmp_path, relay), timeout=30.0, ack_timeout=0.05, cooldown=0.0)
        await asyncio.wait_for(desk.ring(desk.decline), 2.0)
        assert tasks.items[0].declined
        await desk.push.drain()
        assert relay.kinds() == [("ring", "ring")], "手机自己留了通知，不再推一条"

    async def test_a_phone_that_acknowledges_keeps_ringing(self, tmp_path):
        tasks, relay = Tasks(_item("a")), FakeRelay()
        mac, phone = Target(platform="macos"), Phone(tasks)
        desk = Desk(tasks, mac, push=_ringer(tmp_path, relay), ack_timeout=0.05)
        run = asyncio.create_task(desk.dispatcher.run_once())
        await _until(lambda: mac.reports and relay.requests)
        desk.broker.decline("a", mac)
        assert await desk.broker.attach("a", None, phone)
        await asyncio.sleep(0.1)
        assert not run.done()
        assert desk.broker.accept("a", phone)
        assert await run == 1 and tasks.marked == ["a"]

    async def test_declined_on_the_phone_while_the_mac_just_rings_on(self):
        tasks = Tasks(_item("a"))
        phone, mac = Phone(tasks), Target(platform="macos")
        desk = Desk(tasks, phone, mac, timeout=0.05, cooldown=0.0)
        assert await desk.ring(desk.decline) == "a"
        assert mac.taken == [("a", "timeout")]
        assert await desk.ring() is None

    async def test_an_old_app_gets_a_pushed_notice(self, tmp_path):
        tasks, relay = Tasks(_item("a")), FakeRelay()
        desk = Desk(tasks, Phone(tasks), push=_ringer(tmp_path, relay))
        await desk.ring(lambda t: desk.broker.decline(t, desk.targets[0], traced=False))
        await desk.push.drain()
        assert relay.kinds() == [("notice", "missed")]

    async def test_a_late_decline_still_counts(self):
        tasks = Tasks(_item("a"), _item("q", "needs_confirm"))
        desk = Desk(tasks, Phone(tasks), timeout=0.01, cooldown=0.0)
        await desk.dispatcher.declined_late("a")
        await desk.dispatcher.declined_late("q")
        assert [i.declined for i in tasks.items] == [True, False]


class TestOneRingForAll:
    async def test_a_missed_round_counts_for_everything_pending(self):
        tasks = Tasks(_item("a"), _item("b", "failed"), _item("c"))
        desk = Desk(tasks, Phone(tasks), timeout=0.01)
        assert await desk.ring() == "a"
        assert tasks.attempts == ["a", "b", "c"]
        assert await desk.ring() is None, "一起冷却，不接着响下一条"

    async def test_three_rounds_in_all_not_three_each(self):
        tasks = Tasks(_item("a"), _item("b"), _item("c"))
        desk = Desk(tasks, Phone(tasks), timeout=0.01, cooldown=0.0)
        assert [await desk.ring() for _ in range(4)] == ["a", "a", "a", None]

    async def test_one_missed_notice_per_round(self, tmp_path):
        tasks, relay = Tasks(_item("a"), _item("b")), FakeRelay()
        phone = Target(ready=False)
        desk = Desk(tasks, phone, push=_ringer(tmp_path, relay), timeout=0.05)
        await desk.dispatcher.run_once()
        await desk.push.drain()
        assert relay.kinds() == [("ring", "ring"), ("notice", "missed")]

    async def test_arriving_while_it_rings_joins_the_round(self):
        tasks = Tasks(_item("a"))
        desk = Desk(tasks, Phone(tasks), timeout=0.05)
        await desk.ring(lambda _t: tasks.items.append(_item("b")))
        assert tasks.attempts == ["a", "b"] and await desk.ring() is None

    async def test_a_new_approval_is_not_held_back(self):
        tasks = Tasks(_item("a"), _item("b"))
        desk = Desk(tasks, Phone(tasks), timeout=0.01)
        await desk.ring()
        tasks.items.append(_item("q", "needs_plan"))
        assert await desk.ring() == "q"

    async def test_declining_covers_the_finished_ones_but_not_the_approval(self):
        tasks = Tasks(_item("a"), _item("q", "needs_confirm"), _item("b"))
        desk = Desk(tasks, Phone(tasks), cooldown=0.0)
        assert await desk.ring(desk.decline) == "q", "请求领头"
        assert {i.task_id: i.declined for i in tasks.items} == {"a": True, "q": False, "b": True}
        assert await desk.ring(desk.decline) == "q"

    async def test_answered_reads_them_all_in_one_call(self):
        tasks = Tasks(_item("a"), _item("q", "needs_confirm"), _item("b"))
        phone = Phone(tasks)
        desk = Desk(tasks, phone)
        await desk.ring(desk.accept)
        while await desk.dispatcher.run_once():
            pass
        assert phone.played == ["q", "a", "b"] and len(phone.reports) == 1
        assert desk.drained == 1

    async def test_missed_then_answered_reads_the_rest_despite_the_cooldown(self):
        tasks = Tasks(_item("a"), _item("b"))
        phone = Phone(tasks)
        desk = Desk(tasks, phone, timeout=0.01)
        await desk.ring()
        tasks.items.append(_item("q", "needs_confirm"))
        desk.dispatcher._notifiers[0]._timeout = 5.0
        await desk.ring(desk.accept)
        while await desk.dispatcher.run_once():
            pass
        assert phone.played == ["q", "a", "b"]

    async def test_one_that_cannot_be_spoken_does_not_end_the_call(self):
        tasks = Tasks(_item("a"), _item("b"))

        class Mute(Phone):
            async def play_report(self, item):
                if item.task_id == "a":
                    raise ReportSpeechFailed(item)
                return await super().play_report(item)

        phone = Mute(tasks)
        phone.in_call = True
        desk = Desk(tasks, phone)
        assert await desk.dispatcher.run_once() == 0 and desk.drained == 0
        assert await desk.dispatcher.run_once() == 1 and phone.played == ["b"]


    async def test_leaves_a_moment_to_decide_before_the_next_one(self):
        class Decided(Tasks):
            status = "needs_confirm"

            async def get_task(self, task_id):
                return _item(task_id, self.status)

        tasks = Decided(_item("q", "needs_confirm"), _item("a"))
        phone = Phone(tasks)
        phone.in_call = True
        desk = Desk(tasks, phone, decision_pause=60.0)
        await desk.dispatcher.run_once()
        assert await desk.dispatcher.run_once() == 0 and phone.played == ["q"]
        assert desk.drained == 0, "还有一条在等，别收线"
        tasks.status = "running"  # 他批准了
        assert await desk.dispatcher.run_once() == 1 and phone.played == ["q", "a"]

    async def test_hanging_up_between_two_keeps_the_rest_for_later(self):
        tasks = Tasks(_item("a"), _item("b"), _item("c"))
        phone = Phone(tasks)
        phone.in_call = True
        desk = Desk(tasks, phone, cooldown=0.1)
        await desk.dispatcher.run_once()
        phone.in_call = False
        assert await desk.ring() is None, "刚挂，别马上又响"
        await asyncio.sleep(0.12)
        assert await desk.ring(desk.accept) == "b"
        while await desk.dispatcher.run_once():
            pass
        assert phone.played == ["a", "b", "c"] and len(phone.reports) == 1


class TestCallingInLater:
    async def test_starting_a_call_stops_a_ring_but_not_one_being_answered(self, monkeypatch):
        monkeypatch.setattr(ws_server, "CALL_STARTED_GRACE", 0.02)
        monkeypatch.setattr(ws_server, "in_call_now", lambda: True)
        for answer in (True, False):
            tasks = Tasks(_item("a"))
            phone = Phone(tasks)
            desk = Desk(tasks, phone)
            monkeypatch.setattr(ws_server, "_broker", desk.broker)
            monkeypatch.setattr(ws_server, "_dispatcher", desk.dispatcher)

            def act(task_id, desk=desk, answer=answer):
                ws_server.call_started()
                if answer:
                    desk.accept(task_id)

            await desk.ring(act)
            phone.in_call = True
            await desk.dispatcher.run_once()
            assert phone.played == ["a"], "没在接的收了铃，在通话里念；在接的照常念"

    async def test_exhausted_and_declined_ones_are_read_newest_first_with_a_cap(self):
        tasks = Tasks(*(_item(f"old{n}", attempts=3) for n in range(3)), _item("no", declined=True), _item("new"))
        phone = Phone(tasks)
        desk = Desk(tasks, phone)
        phone.in_call = True
        while await desk.dispatcher.run_once():
            pass
        assert phone.played == ["new", "no", "old2"] and MAX_BACKLOG_PER_CALL == 2
        desk.dispatcher.new_call()
        while await desk.dispatcher.run_once():
            pass
        assert phone.played[3:] == ["old1", "old0"]
        assert phone.reports == []

    async def test_an_exhausted_approval_comes_first_and_is_not_capped(self):
        tasks = Tasks(_item("x", attempts=3), _item("q", "needs_confirm", attempts=3), _item("y", attempts=3))
        phone = Phone(tasks)
        phone.in_call = True
        desk = Desk(tasks, phone)
        while await desk.dispatcher.run_once():
            pass
        assert phone.played == ["q", "y", "x"]

    async def test_nothing_rings_for_them_outside_a_call(self):
        tasks = Tasks(_item("x", attempts=3), _item("no", declined=True))
        assert await Desk(tasks, Phone(tasks)).ring() is None


# ── 设置关着（念完就挂）：hold / report_call ─────────────────────


class Hub:
    def __init__(self, *clients):
        self.clients = set(clients)
        self.add_listener = lambda _cb: None


def _app(tasks, monkeypatch, *, on_report=None):
    """一条真的 AppClient + 真的分发器接线（``app_dispatcher``）。"""
    broker, fake = ReportBroker(), FakeServerConn()
    monkeypatch.setattr(ws_server, "_broker", broker)
    monkeypatch.setattr(ws_server, "push_service", lambda: None)
    client = AppClient(WsConnection(fake), tasks, broker)

    async def read(_script, mark, **_):
        await client._conn.send_text("say_end")
        await mark()
        return True

    client.on_report = on_report or read
    dispatcher = ws_server.app_dispatcher(Hub(client), tasks)
    monkeypatch.setattr(ws_server, "_dispatcher", dispatcher)
    return fake, client, dispatcher


def _frames(fake, *types):
    out = [json.loads(raw) for raw in fake.sent if isinstance(raw, str)]
    return [f for f in out if f["type"] in types]


async def _answer(client, dispatcher, fake, **extra):
    before = len(_frames(fake, "report"))
    run = asyncio.create_task(dispatcher.run_once())
    await _until(lambda: len(_frames(fake, "report")) > before)
    lead = _frames(fake, "report")[-1]["task_id"]
    await client.handle_control({"type": "report_accept", "task_id": lead, **extra})
    return run, lead


class TestHeldCall:
    async def test_reads_everything_then_tells_the_phone_to_hang_up(self, monkeypatch):
        tasks = Tasks(_item("a"), _item("b"))
        fake, client, dispatcher = _app(tasks, monkeypatch)
        run, _ = await _answer(client, dispatcher, fake, hold=True)
        assert await run == 1
        while await dispatcher.run_once():
            pass
        calls = [(f["type"], f.get("task_id"), f.get("now")) for f in _frames(fake, "report_call", "say_end")]
        assert calls == [
            ("report_call", "a", "a"), ("say_end", None, None),
            ("report_call", "a", "b"), ("say_end", None, None),
            ("report_call", "a", None),
        ]
        assert tasks.marked == ["a", "b"] and not client.in_call and len(_frames(fake, "report")) == 1

    async def test_an_old_app_sees_what_it_always_saw(self, monkeypatch):
        tasks = Tasks(_item("a"), _item("b"))
        fake, client, dispatcher = _app(tasks, monkeypatch)
        run, _ = await _answer(client, dispatcher, fake)
        await run
        assert _frames(fake, "report_call") == [] and not client.in_call
        run, lead = await _answer(client, dispatcher, fake)
        assert lead == "b", "念完一条就挂，下一条另响"
        await run

    async def test_hanging_up_part_way_leaves_the_rest_for_one_later_call(self, monkeypatch):
        tasks = Tasks(_item("a"), _item("b"), _item("c"))
        stop, reading = asyncio.Event(), []

        async def read(_script, mark, **_):
            reading.append(client._playing_report)
            if client._playing_report == "b":
                await stop.wait()
                return REPORT_CUT
            await mark()
            return True

        fake, client, dispatcher = _app(tasks, monkeypatch, on_report=read)
        client.report_tracker = type("T", (), {"cut_report": lambda _s, _r: stop.set()})()
        run, _ = await _answer(client, dispatcher, fake, hold=True)
        await run
        run = asyncio.create_task(dispatcher.run_once())
        await _until(lambda: reading == ["a", "b"])
        await client.handle_control({"type": "report_decline", "task_id": "a"})  # 手机报的是接起来的那条
        assert await run == 0
        assert tasks.marked == ["a"] and not client.in_call
        assert await dispatcher.run_once() == 0 and len(_frames(fake, "report")) == 1, "不马上又响"
        client.call_probe = lambda: True
        await dispatcher.run_once()
        assert reading[2] == "b", "打回来接着念"

    async def test_hanging_up_between_two_reports(self, monkeypatch):
        tasks = Tasks(_item("a"), _item("b"))
        fake, client, dispatcher = _app(tasks, monkeypatch)
        run, _ = await _answer(client, dispatcher, fake, hold=True)
        await run
        await client.handle_control({"type": "report_decline", "task_id": "a"})
        assert await dispatcher.run_once() == 0 and tasks.marked == ["a"]
        assert len(_frames(fake, "report")) == 1

    async def test_tapping_the_notice_reads_that_one_and_the_rest_follow(self, monkeypatch):
        tasks = Tasks(_item("a"), _item("b", declined=True))
        fake, client, dispatcher = _app(tasks, monkeypatch)
        await client.accept_report("b", hold=True)
        assert tasks.marked == ["b"] and client.in_call
        while await dispatcher.run_once():
            pass
        assert tasks.marked == ["b", "a"] and not client.in_call
        assert _frames(fake, "report") == []
        assert "now" not in _frames(fake, "report_call")[-1]

    async def test_answering_from_a_notice_stops_another_ring(self, monkeypatch):
        tasks = Tasks(_item("a"), _item("b", declined=True))
        fake, client, dispatcher = _app(tasks, monkeypatch)
        run = asyncio.create_task(dispatcher.run_once())
        await _until(lambda: _frames(fake, "report"))
        await client.accept_report("b", hold=True)
        await run
        while await dispatcher.run_once():
            pass
        assert tasks.marked == ["b", "a"]

    async def test_nothing_is_dispatched_while_the_phone_fetches_one_itself(self, monkeypatch):
        tasks = Tasks(_item("a"))
        _, client, dispatcher = _app(tasks, monkeypatch)
        client._report_call, client.fetching_report = "x", True
        assert await dispatcher.run_once() == 0
        assert client._report_call == "x" and tasks.marked == []

    async def test_ringing_decline_after_the_round_ended(self, monkeypatch):
        tasks = Tasks(_item("a"))
        _, client, _d = _app(tasks, monkeypatch)
        await client.handle_control({"type": "report_decline", "task_id": "a"})
        assert not tasks.items[0].declined, "接了又挂的不算「稍后」"
        await client.handle_control({"type": "report_decline", "task_id": "a", "ringing": True})
        assert tasks.items[0].declined

    def test_hello_open_report_carries_hold(self):
        assert ws_server._open_report_hold({"task_id": "a", "hold": True})
        assert not ws_server._open_report_hold({"task_id": "a"}) and not ws_server._open_report_hold("a")


class TestKeysGoToTheRequestJustRead:
    async def test_focus(self, monkeypatch):
        asked = []

        class Client:
            async def pending_decision(self, *args):
                asked.append(args)

        router = DialogRouter(Client(), "x", voice_decisions=False)
        await router.arm()
        tasks = Tasks(_item("q1", "needs_confirm"), _item("q2", "needs_confirm"))
        _, client, _d = _app(tasks, monkeypatch)
        client.report_tracker = type(
            "T", (), {"track_report": lambda *_: None, "untrack_report": lambda *_: None}
        )()
        client.on_request_read = router.focus_on
        for item in list(tasks.items):
            await client.play_report(item)
            await router.arm()
        assert asked == [(), ("q1",), ("q2",)]

    @staticmethod
    def _router(waiting, decided, monkeypatch):
        """``waiting``：还在等的请求 id，按先后；``decided``：批掉了哪些。"""
        from voice_gateway import dialog
        from voice_gateway.taskclient import PendingDecision

        clock = [100.0]
        monkeypatch.setattr(dialog.time, "monotonic", lambda: clock[0])

        class Client:
            async def pending_decision(self, task_id=None):
                if not waiting:
                    return None
                pick = task_id if task_id in waiting else waiting[0]
                return PendingDecision(
                    kind="confirm", task_id=pick, prompt="", options=(), count=len(waiting)
                )

        router = DialogRouter(Client(), "x", voice_decisions=False)

        async def dispatch(_decision):
            decided.append(router.pending.task_id)
            waiting.remove(router.pending.task_id)
            return "ok"

        monkeypatch.setattr(router, "_dispatch", dispatch)
        return router, clock

    async def test_a_key_as_the_next_one_starts_still_answers_the_last(self, monkeypatch):
        waiting, decided = ["q1", "q2"], []
        router, clock = self._router(waiting, decided, monkeypatch)
        router.focus_on("q1")
        clock[0] += 10
        router.focus_on("q2")
        clock[0] += 0.5
        await router.handle_dtmf("1")
        assert decided == ["q1"]
        clock[0] += 5
        await router.handle_dtmf("1")
        assert decided == ["q1", "q2"]

    async def test_a_double_press_never_approves_an_unheard_request(self, monkeypatch):
        waiting, decided = ["q1", "q2"], []
        router, clock = self._router(waiting, decided, monkeypatch)
        router.focus_on("q1")
        clock[0] += 5
        await router.handle_dtmf("1")
        clock[0] += 0.4
        assert await router.handle_dtmf("1") is None  # q2 还没念
        router.focus_on("q2")
        clock[0] += 0.4
        assert await router.handle_dtmf("1") is None  # q2 刚开念
        assert decided == ["q1"]
        clock[0] += 4
        await router.handle_dtmf("1")
        assert decided == ["q1", "q2"]

    async def test_one_request_answers_at_once(self, monkeypatch):
        waiting, decided = ["q1"], []
        router, _ = self._router(waiting, decided, monkeypatch)
        router.focus_on("q1")
        await router.handle_dtmf("1")
        assert decided == ["q1"]
