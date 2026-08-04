"""回电播报调度测试。"""

from __future__ import annotations

import pytest

from voice_gateway.announcer import AnnouncementDispatcher
from voice_gateway.ari import AriError
from voice_gateway.taskclient import PendingAnnouncement, TaskServerError


class FakeTasks:
    def __init__(self, pending=None, *, fail: bool = False, attempt_fail=False) -> None:
        self.pending = pending or []
        self.marked: list[str] = []
        self.attempts: list[str] = []
        self._fail = fail
        self._attempt_fail = attempt_fail

    async def pending_announcements(self):
        if self._fail:
            raise TaskServerError("连不上")
        return self.pending

    async def mark_announced(self, task_id):
        self.marked.append(task_id)

    async def record_announce_attempt(self, task_id):
        if self._attempt_fail:
            raise TaskServerError("记不上")
        self.attempts.append(task_id)


class FakeAri:
    def __init__(self, *, fail: bool = False, busy: bool = False, channels_fail=False) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self._fail = fail
        self._busy = busy
        self._channels_fail = channels_fail

    async def active_channels(self):
        if self._channels_fail:
            raise AriError("查不到")
        return [{"id": "chan-x"}] if self._busy else []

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


def _dispatcher(tasks, ari, **kw):
    params = dict(extension="1000", cooldown=120.0)
    params.update(kw)
    return AnnouncementDispatcher(tasks, ari, **params)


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
