# SPDX-License-Identifier: AGPL-3.0-only
"""播报分发测试。

分两层：

- **电话那条通道**（``TestDispatch`` 及其后）—— M6 把 ``_place_call`` 搬进了
  :class:`~voice_gateway.notifier.SipNotifier`，行为一行没改，所以这些用例
  连断言都没动，只换了构造方式。它们是"搬家没搬坏"的证据。
- **分发顺序与新通道**（``TestOrdering`` 之后）—— WS → Bark → SIP 的优先级、
  响铃与接听、认领。
"""

from __future__ import annotations

import asyncio

import pytest

from voice_gateway.announcer import AnnouncementDispatcher
from voice_gateway.ari import AriError
from voice_gateway.notifier import (
    BarkNotifier,
    ReportBroker,
    SipNotifier,
    WsNotifier,
)
from voice_gateway.taskclient import PendingAnnouncement, TaskServerError


class FakeTasks:
    def __init__(self, pending=None, *, fail: bool = False, attempt_fail=False) -> None:
        self.pending = pending or []
        self.marked: list[str] = []
        self.attempts: list[str] = []
        self.claims: list[tuple[str, str]] = []
        self.preempts: list[bool] = []
        # 认领接口的答复。None = 一律准；否则按 task_id 查表。
        self.claim_answers: dict[str, bool] | None = None
        self.claim_fails = False
        self._fail = fail
        self._attempt_fail = attempt_fail

    async def claim_announcement(self, task_id, *, owner, ttl=90.0, preempt=False):
        if self.claim_fails:
            raise TaskServerError("认领不了")
        self.claims.append((task_id, owner))
        self.preempts.append(preempt)
        if preempt:
            return True
        if self.claim_answers is None:
            return True
        return self.claim_answers.get(task_id, True)

    async def pending_announcements(self):
        if self._fail:
            raise TaskServerError("连不上")
        return self.pending

    async def mark_announced(self, task_id, *, status=None):
        self.marked.append(task_id)

    async def record_announce_attempt(self, task_id):
        if self._attempt_fail:
            raise TaskServerError("记不上")
        self.attempts.append(task_id)


class FakeAri:
    def __init__(
        self, *, fail: bool = False, busy: bool = False, channels_fail=False,
        endpoint: str | None = "online",
    ) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self._fail = fail
        self._busy = busy
        self._channels_fail = channels_fail
        # 分机注册状态。None = 查询失败。
        self._endpoint = endpoint

    async def active_channels(self):
        if self._channels_fail:
            raise AriError("查不到")
        return [{"id": "chan-x"}] if self._busy else []

    async def endpoint_state(self, technology, resource):
        if self._endpoint is None:
            raise AriError("查不到分机")
        return self._endpoint

    async def originate(self, endpoint, *, app_args=(), caller_id=None, **_kw):
        if self._fail:
            raise AriError("拨不通")
        self.calls.append((endpoint, tuple(app_args)))
        return f"chan-{len(self.calls)}"


def _item(task_id="t-1", *, status="done", announcement="干完了。", attempts=0):
    return PendingAnnouncement(
        task_id=task_id,
        status=status,
        announcement=announcement,
        instruction="干活",
        attempts=attempts,
    )


def _dispatcher(tasks, ari, *, max_attempts=3, extension="1000", **kw):
    """只挂 SIP 一条通道的分发器 —— M6 之前那个的等价物。"""
    params = dict(cooldown=120.0)
    params.update(kw)
    sip = SipNotifier(tasks, ari, extension=extension, max_attempts=max_attempts)
    return AnnouncementDispatcher(tasks, [sip], **params)


class TestDispatch:
    async def test_places_a_call_for_a_pending_announcement(self):
        tasks, ari = FakeTasks([_item()]), FakeAri()
        assert await _dispatcher(tasks, ari).run_once() == 1

        endpoint, args = ari.calls[0]
        assert endpoint == "PJSIP/1000"
        assert args == ("announce", "t-1")

    async def test_nothing_pending_places_no_call(self):
        ari = FakeAri()
        assert await _dispatcher(FakeTasks([]), ari).run_once() == 0
        assert ari.calls == []

    async def test_only_one_call_per_round(self):
        """同时打两个电话给同一个人没有意义，两路播报还会互相抢占。"""
        tasks = FakeTasks([_item("t-1"), _item("t-2"), _item("t-3")])
        ari = FakeAri()
        assert await _dispatcher(tasks, ari).run_once() == 1
        assert len(ari.calls) == 1


class TestLineBusy:
    """线路忙时绝不拨号。

    这条比「每轮只拨一路」重要得多：后者每轮挑的是**不同**的任务，队列里
    积压 30 个就会变成每几秒拨一个新号码的连环呼叫。实测把手机打炸了。
    """

    async def test_no_call_while_a_channel_is_active(self):
        tasks = FakeTasks([_item("t-1"), _item("t-2")])
        ari = FakeAri(busy=True)
        assert await _dispatcher(tasks, ari).run_once() == 0
        assert ari.calls == []

    async def test_a_backlog_does_not_become_a_call_storm(self):
        """队列积压 30 个任务，线路忙的情况下一个都不该拨出去。"""
        tasks = FakeTasks([_item(f"t-{i}") for i in range(30)])
        ari = FakeAri(busy=True)
        dispatcher = _dispatcher(tasks, ari, cooldown=0.0)

        for _ in range(10):
            await dispatcher.run_once()
        assert ari.calls == []

    async def test_backlog_is_drained_one_at_a_time_when_idle(self):
        """线路空闲时也只拨队首那一个，靠下一轮继续。"""
        tasks = FakeTasks([_item(f"t-{i}") for i in range(30)])
        ari = FakeAri()
        assert await _dispatcher(tasks, ari, cooldown=0.0).run_once() == 1
        assert len(ari.calls) == 1

    async def test_unknown_line_state_means_no_call(self):
        """拿不到通道状态时宁可不拨 —— 打扰的代价远大于晚播报一轮。"""
        tasks = FakeTasks([_item()])
        ari = FakeAri(channels_fail=True)
        assert await _dispatcher(tasks, ari).run_once() == 0
        assert ari.calls == []

    async def test_task_without_an_announcement_is_skipped(self):
        ari = FakeAri()
        tasks = FakeTasks([_item(announcement="")])
        assert await _dispatcher(tasks, ari).run_once() == 0

    async def test_needs_confirm_tasks_are_also_called(self):
        """待确认不是终态，但同样要回拨 —— 那正是要请用户决策的时候。"""
        tasks = FakeTasks([_item(status="needs_confirm", announcement="要我继续吗？")])
        ari = FakeAri()
        assert await _dispatcher(tasks, ari).run_once() == 1


class TestCooldown:
    async def test_same_task_is_not_redialed_immediately(self):
        """没接、占线、软电话在后台都会让呼出失败，任务会一直留在队列里。
        没有冷却就会变成每几秒骚扰一次。"""
        tasks, ari = FakeTasks([_item()]), FakeAri()
        dispatcher = _dispatcher(tasks, ari)

        await dispatcher.run_once()
        await dispatcher.run_once()
        await dispatcher.run_once()
        assert len(ari.calls) == 1

    async def test_retries_after_the_cooldown(self):
        tasks, ari = FakeTasks([_item()]), FakeAri()
        dispatcher = _dispatcher(tasks, ari, cooldown=0.0)

        await dispatcher.run_once()
        await dispatcher.run_once()
        assert len(ari.calls) == 2

    async def test_a_failed_call_still_counts_towards_cooldown(self):
        """拨不通也要计入冷却，否则失败会变成疯狂重拨。"""
        tasks, ari = FakeTasks([_item()]), FakeAri(fail=True)
        dispatcher = _dispatcher(tasks, ari)

        assert await dispatcher.run_once() == 0
        assert await dispatcher.run_once() == 0


class TestGivingUp:
    """试满次数就不再打，改在用户主动打进来时告知。

    iOS 上软电话退到后台就打不进去，没有上限的话任务会永远留在队列里
    每两分钟骚扰一次。
    """

    async def test_stops_calling_after_the_attempt_limit(self):
        tasks = FakeTasks([_item(attempts=3)])
        ari = FakeAri()
        assert await _dispatcher(tasks, ari, max_attempts=3).run_once() == 0
        assert ari.calls == []

    async def test_still_calls_below_the_limit(self):
        tasks = FakeTasks([_item(attempts=2)])
        ari = FakeAri()
        assert await _dispatcher(tasks, ari, max_attempts=3).run_once() == 1

    async def test_attempt_is_recorded_before_dialing(self):
        """先记账再拨号：反过来的话拨号抛异常就漏记，次数永远到不了上限。"""
        tasks, ari = FakeTasks([_item()]), FakeAri(fail=True)
        await _dispatcher(tasks, ari).run_once()
        assert tasks.attempts == ["t-1"], "拨号失败也必须记上这一次"

    async def test_no_dial_when_the_attempt_cannot_be_recorded(self):
        """记不上账就别拨 —— 否则会变成不计次数的无限重拨。"""
        tasks = FakeTasks([_item()], attempt_fail=True)
        ari = FakeAri()
        assert await _dispatcher(tasks, ari).run_once() == 0
        assert ari.calls == []

    async def test_undelivered_lists_only_exhausted_tasks(self):
        tasks = FakeTasks(
            [_item("t-1", attempts=3), _item("t-2", attempts=1), _item("t-3", attempts=5)]
        )
        undelivered = await _dispatcher(tasks, FakeAri(), max_attempts=3).undelivered()
        assert [i.task_id for i in undelivered] == ["t-1", "t-3"]

    async def test_undelivered_skips_tasks_without_a_script(self):
        tasks = FakeTasks([_item(attempts=9, announcement="")])
        assert await _dispatcher(tasks, FakeAri()).undelivered() == []

    async def test_undelivered_survives_a_backend_failure(self):
        assert await _dispatcher(FakeTasks(fail=True), FakeAri()).undelivered() == []


class TestResilience:
    async def test_task_server_failure_is_survived(self):
        ari = FakeAri()
        assert await _dispatcher(FakeTasks(fail=True), ari).run_once() == 0

    async def test_ari_failure_does_not_raise(self):
        tasks, ari = FakeTasks([_item()]), FakeAri(fail=True)
        assert await _dispatcher(tasks, ari).run_once() == 0

    async def test_dispatcher_does_not_mark_announced_itself(self):
        """销账要等播报稿真的念完，由会话侧回调完成。
        在这里销账会让没接通的电话也被当成已播报。"""
        tasks, ari = FakeTasks([_item()]), FakeAri()
        await _dispatcher(tasks, ari).run_once()
        assert tasks.marked == []

    @pytest.mark.parametrize("count", [1, 5, 20])
    async def test_handles_any_queue_depth(self, count):
        tasks = FakeTasks([_item(f"t-{i}") for i in range(count)])
        assert await _dispatcher(tasks, FakeAri()).run_once() == 1


# ── M6：分发顺序与新通道 ────────────────────────────────


class FakeTarget:
    """一条 App 连接的替身，够 WsNotifier / ReportBroker 用。"""

    def __init__(self, *, ready: bool = True, play_ok: bool = True) -> None:
        self.can_report = ready
        self.reports: list[str] = []
        self.taken: list[tuple[str, str]] = []
        self.played: list[str] = []
        self._play_ok = play_ok

    async def send_report(self, item):
        self.reports.append(item.task_id)

    async def send_report_taken(self, task_id, reason):
        self.taken.append((task_id, reason))

    async def play_report(self, item):
        self.played.append(item.task_id)
        return self._play_ok


class FakeBark:
    """记下 POST 了什么的假 httpx 客户端。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.posts: list[tuple[str, dict]] = []
        self._fail = fail

    async def post(self, url, *, json=None, timeout=None):
        if self._fail:
            raise RuntimeError("推不出去")
        self.posts.append((url, json or {}))

        class _Response:
            def raise_for_status(self):
                return None

        return _Response()


def _ws(tasks, targets, broker=None, **kw):
    return WsNotifier(tasks, lambda: targets, broker or ReportBroker(), **kw)


class TestOrdering:
    """WS（有连接）→ Bark（已配置）→ SIP。每一条的落点都不一样，
    错一个顺位的表现分别是：该响铃的时候打电话、App 在线却发推送、
    以及最糟的——三样一起来。"""

    async def test_ws_wins_when_an_app_is_connected(self):
        tasks = FakeTasks([_item()])
        target, ari = FakeTarget(), FakeAri()
        bark = FakeBark()
        broker = ReportBroker()
        dispatcher = AnnouncementDispatcher(
            tasks,
            [
                _ws(tasks, [target], broker),
                BarkNotifier("http://bark.local", "k1", client=bark),
                SipNotifier(tasks, ari, extension="1000"),
            ],
        )
        ring = asyncio.create_task(dispatcher.run_once())
        await _until(lambda: target.reports == ["t-1"])
        assert broker.accept("t-1", target)
        assert await ring == 1

        assert target.played == ["t-1"]
        assert bark.posts == [], "App 在线时不该发推送"
        assert ari.calls == [], "App 在线时不该打电话"

    async def test_bark_takes_over_when_no_app_is_connected(self):
        tasks = FakeTasks([_item()])
        bark, ari = FakeBark(), FakeAri()
        dispatcher = AnnouncementDispatcher(
            tasks,
            [
                _ws(tasks, []),
                BarkNotifier("http://bark.local", "k1", client=bark),
                SipNotifier(tasks, ari, extension="1000"),
            ],
        )
        assert await dispatcher.run_once() == 1
        assert len(bark.posts) == 1
        assert ari.calls == []

    async def test_sip_is_the_last_resort(self):
        """WS 没连接、Bark 没配置，才轮到电话。"""
        tasks = FakeTasks([_item()])
        ari = FakeAri()
        dispatcher = AnnouncementDispatcher(
            tasks,
            [_ws(tasks, []), BarkNotifier("", ""), SipNotifier(tasks, ari, extension="1000")],
        )
        assert await dispatcher.run_once() == 1
        assert ari.calls[0][1] == ("announce", "t-1")

    async def test_ws_hands_over_to_bark_after_three_misses(self):
        """响了三次没人接就别再响了，改推一条通知。"""
        tasks = FakeTasks([_item(attempts=3)])
        target, bark = FakeTarget(), FakeBark()
        dispatcher = AnnouncementDispatcher(
            tasks,
            [
                _ws(tasks, [target]),
                BarkNotifier("http://bark.local", "k1", client=bark),
            ],
        )
        assert await dispatcher.run_once() == 1
        assert target.reports == [], "试满次数之后不该再响铃"
        assert len(bark.posts) == 1

    async def test_a_dead_channel_does_not_block_the_next_one(self):
        """一条通道抛异常，后面那条还得照试 —— 那正是分层兜底的意义。"""

        class Exploding:
            name = "boom"

            async def ready(self):
                return True

            def wants(self, item):
                return True

            async def notify(self, item):
                raise RuntimeError("炸了")

        tasks = FakeTasks([_item()])
        ari = FakeAri()
        dispatcher = AnnouncementDispatcher(
            tasks, [Exploding(), SipNotifier(tasks, ari, extension="1000")]
        )
        assert await dispatcher.run_once() == 1
        assert len(ari.calls) == 1

    async def test_an_exhausted_head_does_not_block_the_queue(self):
        """队首那条谁都不要了，后面的还得播 —— 否则一条卡死的播报会把
        整个队列堵住，而它自己永远不会消失（没销账）。"""
        tasks = FakeTasks([_item("t-old", attempts=9), _item("t-new")])
        ari = FakeAri()
        assert await _dispatcher(tasks, ari, max_attempts=3).run_once() == 1
        assert ari.calls[0][1] == ("announce", "t-new")


class TestWsRinging:
    """响铃 → 接听 → 念完销账。销账挂在"念完"上，不挂在"推出去"上：
    推一帧 report 什么都不证明，App 可能锁着屏、可能已经被系统冻住。"""

    async def test_accepting_plays_and_marks_it_announced(self):
        tasks = FakeTasks([_item()])
        target, broker = FakeTarget(), ReportBroker()
        notifier = _ws(tasks, [target], broker)

        ring = asyncio.create_task(notifier.notify(_item()))
        await _until(lambda: target.reports == ["t-1"])
        assert broker.accept("t-1", target)
        assert await ring is True
        assert target.played == ["t-1"]
        # 响铃本身要记一次尝试，否则"三次之后转 Bark"永远不会发生
        assert tasks.attempts == ["t-1"]

    async def test_nobody_answers_within_the_timeout(self):
        """60 秒没人接算这次失败，走原有的重试计数。"""
        tasks = FakeTasks([_item()])
        target = FakeTarget()
        notifier = _ws(tasks, [target], timeout=0.05)

        assert await notifier.notify(_item()) is False
        assert target.played == []
        assert tasks.attempts == ["t-1"], "没人接也要记上这一次"
        assert tasks.marked == [], "没念出来就不许销账"
        # 铃要收起来，否则 App 上会一直挂着一通打不通的"来电"
        assert target.taken == [("t-1", "timeout")]

    async def test_declining_fails_fast(self):
        """按了「稍后」就不必再等满 60 秒。"""
        tasks = FakeTasks([_item()])
        target, broker = FakeTarget(), ReportBroker()
        notifier = _ws(tasks, [target], broker, timeout=30.0)

        ring = asyncio.create_task(notifier.notify(_item()))
        await _until(lambda: target.reports == ["t-1"])
        broker.decline("t-1", target)
        assert await ring is False
        assert target.taken == [("t-1", "declined")]

    async def test_every_connection_rings_and_the_loser_gets_report_taken(self):
        """Mac 和手机可能都开着：全推，谁先接谁播，其余的收起铃。"""
        tasks = FakeTasks([_item()])
        mac, phone = FakeTarget(), FakeTarget()
        broker = ReportBroker()
        notifier = _ws(tasks, [mac, phone], broker)

        ring = asyncio.create_task(notifier.notify(_item()))
        await _until(lambda: mac.reports and phone.reports)
        assert broker.accept("t-1", phone)
        assert await ring is True

        assert phone.played == ["t-1"] and mac.played == []
        assert mac.taken == [("t-1", "taken")]
        assert phone.taken == [], "接的那个不该收到 report_taken"

    async def test_a_second_accept_loses_the_race(self):
        tasks = FakeTasks([_item()])
        mac, phone = FakeTarget(), FakeTarget()
        broker = ReportBroker()
        ring = asyncio.create_task(_ws(tasks, [mac, phone], broker).notify(_item()))
        await _until(lambda: mac.reports and phone.reports)

        assert broker.accept("t-1", mac) is True
        assert broker.accept("t-1", phone) is False
        await ring

    async def test_one_declining_connection_does_not_silence_the_others(self):
        """Mac 上顺手点掉「稍后」不该让手机那边的铃也停掉。"""
        tasks = FakeTasks([_item()])
        mac, phone = FakeTarget(), FakeTarget()
        broker = ReportBroker()
        ring = asyncio.create_task(
            _ws(tasks, [mac, phone], broker, timeout=1.0).notify(_item())
        )
        await _until(lambda: mac.reports and phone.reports)

        broker.decline("t-1", mac)
        await asyncio.sleep(0)
        assert not ring.done()
        assert broker.accept("t-1", phone) is True
        assert await ring is True

    async def test_a_connection_without_audio_is_not_rung(self):
        """语音链路还没起来的连接不算数：用户接了却听不到声音，比没响还糟。"""
        tasks = FakeTasks([_item()])
        cold = FakeTarget(ready=False)
        notifier = _ws(tasks, [cold])
        assert await notifier.ready() is False
        assert await notifier.notify(_item()) is False
        assert cold.reports == []

    async def test_playback_failure_is_not_a_delivery(self):
        """念不出来（TTS 挂了、连接断了）就不算送达，任务留在队列里。"""
        tasks = FakeTasks([_item()])
        target, broker = FakeTarget(play_ok=False), ReportBroker()
        ring = asyncio.create_task(_ws(tasks, [target], broker).notify(_item()))
        await _until(lambda: target.reports == ["t-1"])
        broker.accept("t-1", target)
        assert await ring is False


class TestBarkPayload:
    """发错了的表现是手机上弹出一条点不开的通知 —— 而那时人不在电脑前，
    查不了。所以请求体逐字段断言。"""

    def _payload(self, item, **kw):
        return BarkNotifier("http://bark.local", "key1", **kw).payload(item)

    def test_the_deep_link_carries_both_ids(self):
        item = PendingAnnouncement(
            task_id="t-9", status="done", announcement="干完了。",
            instruction="干活", agent_session_id="s-3",
        )
        url = self._payload(item)["url"]
        assert url.startswith("speech2agent://report?")
        assert "task=t-9" in url and "session=s-3" in url

    def test_a_task_without_a_session_still_links(self):
        assert self._payload(_item())["url"] == "speech2agent://report?task=t-1"

    def test_waiting_states_say_they_need_you(self):
        assert self._payload(_item(status="needs_confirm"))["title"] == "需要你批准"
        assert self._payload(_item(status="needs_plan"))["title"] == "需要你批准"
        assert self._payload(_item(status="done"))["title"] == "任务完成"

    def test_the_body_carries_the_script_and_the_call_to_action(self):
        body = self._payload(_item(announcement="改完了三个文件。"))["body"]
        assert "改完了三个文件。" in body
        assert "点开听播报" in body

    def test_sound_and_level_are_optional(self):
        plain = self._payload(_item())
        assert "sound" not in plain and "level" not in plain
        loud = self._payload(_item(), sound="alarm", level="timeSensitive")
        assert loud["sound"] == "alarm" and loud["level"] == "timeSensitive"

    async def test_it_posts_to_url_slash_key(self):
        client = FakeBark()
        notifier = BarkNotifier("http://bark.local/", "key1/", client=client)
        assert await notifier.notify(_item()) is True
        assert client.posts[0][0] == "http://bark.local/key1"

    async def test_an_unconfigured_bark_is_never_ready(self):
        assert await BarkNotifier("", "").ready() is False
        assert await BarkNotifier("http://bark.local", "").ready() is False

    async def test_a_push_failure_does_not_raise(self):
        notifier = BarkNotifier("http://bark.local", "k", client=FakeBark(fail=True))
        assert await notifier.notify(_item()) is False

    async def test_a_task_is_only_pushed_once(self):
        """推送已经躺在通知中心里了，每两分钟再推一条只是刷屏。"""
        client = FakeBark()
        notifier = BarkNotifier("http://bark.local", "k", client=client)
        item = _item()
        assert await notifier.notify(item) is True
        assert notifier.wants(item) is False

    async def test_a_failed_push_may_be_retried(self):
        notifier = BarkNotifier("http://bark.local", "k", client=FakeBark(fail=True))
        await notifier.notify(_item())
        assert notifier.wants(_item()) is True


class TestClaiming:
    """两个网关进程轮询同一个队列，同一条播报只该有一个进程去通知。"""

    async def test_a_claimed_task_is_skipped_by_the_other_process(self):
        tasks = FakeTasks([_item("t-1"), _item("t-2")])
        tasks.claim_answers = {"t-1": False}
        ari = FakeAri()
        dispatcher = _dispatcher(tasks, ari, owner="sip")
        assert await dispatcher.run_once() == 1
        # t-1 归别人了，本轮改播 t-2 —— 而不是整轮罢工
        assert ari.calls[0][1] == ("announce", "t-2")

    async def test_the_owner_is_sent_along(self):
        tasks = FakeTasks([_item()])
        await _dispatcher(tasks, FakeAri(), owner="app").run_once()
        assert tasks.claims == [("t-1", "app")]

    async def test_no_owner_means_no_claiming(self):
        """单进程部署（M6 之前的形态）行为一字不变。"""
        tasks = FakeTasks([_item()])
        await _dispatcher(tasks, FakeAri()).run_once()
        assert tasks.claims == []

    async def test_a_broken_claim_endpoint_still_announces(self):
        """重复播报是烦人，认领挂了就整条链路不播报是致命的。"""
        tasks = FakeTasks([_item()])
        tasks.claim_fails = True
        ari = FakeAri()
        assert await _dispatcher(tasks, ari, owner="sip").run_once() == 1


async def _until(predicate, timeout=1.0):
    """等一个条件成立。响铃发生在另一个任务里，直接断言会撞上时序。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("等超时了")


# ── 2026-09-28：只报三类事 + 通话中直接念 ──────────────────


class TestOnlyThreeKindsAreSpoken:
    async def test_cancelled_is_settled_silently_without_ringing(self):
        tasks = FakeTasks([_item("t-c", status="cancelled", announcement="好的，那件事就不做了。")])
        target = FakeTarget()
        dispatcher = AnnouncementDispatcher(tasks, [_ws(tasks, [target])])
        assert await dispatcher.run_once() == 0
        assert tasks.marked == ["t-c"], "不念也要销账，否则每轮都会再来"
        assert target.reports == [] and target.played == []

    async def test_a_silent_one_does_not_block_the_next_spoken_one(self):
        tasks = FakeTasks(
            [
                _item("t-c", status="cancelled", announcement="好的，已经取消了。"),
                _item("t-d", status="done", announcement="改好了。"),
            ]
        )
        target = FakeTarget()
        broker = ReportBroker()
        dispatcher = AnnouncementDispatcher(tasks, [_ws(tasks, [target], broker)])
        run = asyncio.create_task(dispatcher.run_once())
        for _ in range(20):
            await asyncio.sleep(0)
        assert target.reports == ["t-d"]
        broker.accept("t-d", target)
        assert await run == 1
        assert "t-c" in tasks.marked

    @pytest.mark.parametrize("status", ["done", "failed", "needs_confirm", "needs_plan", "needs_choice"])
    async def test_the_three_kinds_still_ring(self, status):
        tasks = FakeTasks([_item("t-1", status=status)])
        target = FakeTarget()
        dispatcher = AnnouncementDispatcher(
            tasks, [_ws(tasks, [target], timeout=0.01)]
        )
        await dispatcher.run_once()
        assert target.reports == ["t-1"]


class TestInCallPlaysDirectly:
    async def test_a_target_in_a_call_plays_without_ringing(self):
        broker = ReportBroker()
        idle, calling = FakeTarget(), FakeTarget()
        calling.in_call = True
        ok = await broker.ring(_item("t-9"), [idle, calling], timeout=5)
        assert ok is True
        assert calling.played == ["t-9"]
        assert calling.reports == [], "用户就在电话上，不响铃"
        assert idle.reports == [] and idle.played == []


# ── 2026-09-28 晚：通话中的汇报当场念，别被冷却和别的进程的租约挡住 ──────


class TestCooldownIsPerStatus:
    async def test_done_right_after_the_approval_prompt_is_not_cooled_down(self):
        """真机：念完「要你批准」40 秒后任务做完了，done 的汇报被同一个任务的
        120 秒冷却挡了两分钟，期间被 SIP 进程抢走。"""
        target = FakeTarget()
        target.in_call = True
        tasks = FakeTasks([_item("t-1", status="needs_confirm")])
        dispatcher = AnnouncementDispatcher(tasks, [_ws(tasks, [target])], cooldown=120.0)
        assert await dispatcher.run_once() == 1
        tasks.pending = [_item("t-1", status="done", announcement="做完了。")]
        assert await dispatcher.run_once() == 1
        assert target.played == ["t-1", "t-1"]

    async def test_the_same_status_is_still_cooled_down(self):
        target = FakeTarget(play_ok=False)
        target.in_call = True
        tasks = FakeTasks([_item("t-1", status="done")])
        dispatcher = AnnouncementDispatcher(tasks, [_ws(tasks, [target])], cooldown=120.0)
        await dispatcher.run_once()
        await dispatcher.run_once()
        assert target.played == ["t-1"]


class TestPreemptInCall:
    async def test_in_call_claims_with_preempt(self):
        """SIP 进程拿着租约（去拨一个没注册的分机）时，通话里的这条照样当场念。"""
        target = FakeTarget()
        target.in_call = True
        tasks = FakeTasks([_item("t-1")])
        tasks.claim_answers = {"t-1": False}  # 别人拿着
        dispatcher = AnnouncementDispatcher(
            tasks, [_ws(tasks, [target])], owner="app", preempt=lambda _i: True
        )
        assert await dispatcher.run_once() == 1
        assert tasks.preempts == [True]
        assert target.played == ["t-1"] and target.reports == [], "不响铃，当场念"

    async def test_not_in_call_respects_the_other_lease(self):
        target = FakeTarget()
        tasks = FakeTasks([_item("t-1")])
        tasks.claim_answers = {"t-1": False}
        dispatcher = AnnouncementDispatcher(
            tasks, [_ws(tasks, [target])], owner="app", preempt=lambda _i: False
        )
        assert await dispatcher.run_once() == 0
        assert tasks.preempts == [False]
        assert target.reports == [] and target.played == []

    async def test_a_broken_preempt_probe_falls_back_to_a_plain_claim(self):
        def boom(_item):
            raise RuntimeError("炸了")

        tasks = FakeTasks([_item("t-1")])
        target = FakeTarget()
        target.in_call = True
        dispatcher = AnnouncementDispatcher(tasks, [_ws(tasks, [target])], owner="app", preempt=boom)
        assert await dispatcher.run_once() == 1
        assert tasks.preempts == [False]


class TestInCallQueuesBehindSpeech:
    async def test_a_report_waits_for_the_current_sentence_then_plays(self):
        """agent 正在说别的：排队念完再说，不丢、不改成来电。"""
        gate = asyncio.Event()
        order: list[str] = []

        class SpeakingTarget(FakeTarget):
            async def play_report(self, item):
                await gate.wait()
                order.append(item.task_id)
                return True

        target = SpeakingTarget()
        target.in_call = True
        tasks = FakeTasks([_item("t-1")])
        dispatcher = AnnouncementDispatcher(tasks, [_ws(tasks, [target])])
        run = asyncio.create_task(dispatcher.run_once())
        await asyncio.sleep(0.02)
        assert order == [] and target.reports == []
        gate.set()
        assert await run == 1
        assert order == ["t-1"] and target.reports == []


class TestSipSkipsAnUnregisteredPhone:
    async def test_offline_extension_is_not_ready(self):
        """分机没注册：别认领、别拨（拨了只会 Allocation failed，还占 90 秒租约）。"""
        tasks, ari = FakeTasks([_item()]), FakeAri(endpoint="offline")
        assert await _dispatcher(tasks, ari, owner="sip").run_once() == 0
        assert ari.calls == [] and tasks.claims == []

    @pytest.mark.parametrize("endpoint", ["online", "unknown", None])
    async def test_online_unknown_or_unqueryable_still_dials(self, endpoint):
        tasks, ari = FakeTasks([_item()]), FakeAri(endpoint=endpoint)
        assert await _dispatcher(tasks, ari).run_once() == 1
