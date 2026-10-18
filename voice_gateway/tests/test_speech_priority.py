# SPDX-License-Identifier: AGPL-3.0-only
"""播报有优先级：决定类的能打断重听 / 进度，汇报被打断不丢（2026-10-06 B3）。

用户原话：「如果有多个播报存在会积压，比如在活干完的前一段时间点击了重听他会重新播报上
一次，之后在这个过程中要是又有要批准的任务并且又点击了自动会有点乱，是这样，自动批准，
或者决策的优先级肯定要比重播高，所以它们应该是可以打断重播的」。

优先级表在决策记录（2026-10-06 B3）和 ``speech_floor`` 模块文件头。这里每条用例驱动真的
``CallSession`` + ``AppClient`` + ``DialogRouter`` + ``KeyDesk``（和 ``run_session`` 同一个
``app_dtmf_handler``；``Rig`` 从第九轮的测试里借），断言**最终念出来的顺序**、哪些被
``say_abort`` 停在半路、哪些被丢掉 / 排回去从头念、销账了几次。
"""

from __future__ import annotations

import asyncio

import pytest
from test_progress_repeat import DONE, REQUEST, RUNNING, Rig, _running
from test_session_call import _settle
from test_stale_report import _until

from voice_gateway.announcer import AnnouncementDispatcher
from voice_gateway.dialog import (
    APP_DECISION_HELP,
    DECISION_CONFIRM_ALLOW,
    DECISION_CONFIRM_AUTO,
    DECISION_CONFIRM_DENY,
    render_announcement,
)
from voice_gateway.notifier import ReportYielded
from voice_gateway.session import Urgent
from voice_gateway.speech_floor import PREEMPTS, SpeechFloor, SpeechPriority, preempts
from voice_gateway.taskclient import PendingAnnouncement, PendingDecision, SpokenReply

OLD = "上一件事：测试全过了，一共 42 条。"
OLD_SCRIPT = f"{OLD} 汇报完毕。"
DONE_SCRIPT = f"{DONE} 汇报完毕。"
AUTO_ON_REPLY = "自动批准已打开。"
YIELD = "让位给更要紧的话"
NOTHING_PENDING = "现在没有需要确认的任务。"


def _with_auto(rig: Rig) -> Rig:
    """假 task-server 加上自动批准开关（按 5）。"""
    state = {"auto": False}

    async def toggle_auto():
        state["auto"] = not state["auto"]
        if state["auto"]:
            rig.tasks.pending = None
            return SpokenReply(spoken=AUTO_ON_REPLY)
        return SpokenReply(spoken="自动批准已关闭。")

    async def auto_enabled():
        return state["auto"]

    rig.tasks.toggle_auto = toggle_auto
    rig.tasks.auto_enabled = auto_enabled
    return rig


def _request(rig: Rig, task_id: str = "t1") -> PendingAnnouncement:
    rig.tasks.pending = PendingDecision(
        kind="confirm", task_id=task_id, prompt=REQUEST, options=(), count=1
    )
    return rig.item("needs_confirm", task_id=task_id, text=REQUEST)


def _script(item: PendingAnnouncement) -> str:
    return render_announcement(item, confirm_help=APP_DECISION_HELP)


def _aborts(rig: Rig, mark: int = 0) -> list[str]:
    return [entry[1] for entry in rig.tl.items[mark:] if entry[0] == "say_abort"]


def _frames_of(rig: Rig, text: str, mark: int = 0) -> int:
    """``mark`` 之后 ``text`` 那几遍一共推了几帧。"""
    count, inside = 0, False
    for entry in rig.tl.items[mark:]:
        if entry[0] == "say_start":
            inside = entry[1] == text
        elif entry[0] == "say_end":
            inside = False
        elif entry[0] == "frame" and inside:
            count += 1
    return count


def _frames_since(rig: Rig, mark: int) -> int:
    return [entry[0] for entry in rig.tl.items[mark:]].count("frame")


async def _speaking(rig: Rig, text: str, frames: int = 20) -> None:
    """等到 ``text`` （从现在起）开念、并且已经推了 ``frames`` 帧。"""
    since = rig.mark()

    def ready() -> bool:
        items = rig.tl.items
        for i in range(len(items) - 1, since - 1, -1):
            if items[i][0] == "say_start":
                if items[i][1] != text:
                    return False
                return [e[0] for e in items[i:]].count("frame") >= frames
        return False

    await _until(ready, limit=4000)


async def _with_memo(rig: Rig) -> None:
    """先念完一条旧汇报：按 0 重听的就是它。"""
    await rig.read_report(rig.item("done", task_id="t0", text=OLD))
    await rig.quiet()


# ── 用户原话里的那个场景 ──────────────────────────────────────────────


class TestTheUsersScenario:
    async def test_repeat_then_request_then_auto_then_report(self):
        """「点了重听 → 重听念着 → 来了批准请求 → 按 5 打开自动」→ 之后任务做完的汇报。

        期望：重听被请求打断、丢掉；请求念着按 5 → 请求停（过时撤回）、紧跟「好，自动批准
        已打开」；然后汇报正常念。不交错、不重复、顺序不乱。
        """
        rig = _with_auto(Rig())
        _running(rig)
        await rig.start()
        await _with_memo(rig)
        mark = rig.mark()

        rig.press("0")  # 重听
        await _speaking(rig, OLD_SCRIPT)

        request = _request(rig)
        await rig.event(id="t1", status="needs_confirm", announcement=REQUEST, announced=False)
        reading = asyncio.create_task(rig.read_report(request))  # 分发器念请求
        await _speaking(rig, _script(request))

        rig.press("5")  # 自动批准
        await reading
        await rig.event(id="t1", status="done", announcement=DONE, announced=False)
        await rig.read_report(rig.item("done", task_id="t1", text=DONE))  # 分发器念汇报
        await rig.quiet()

        assert rig.says_since(mark) == [
            OLD_SCRIPT,           # 重听（被打断）
            _script(request),     # 请求（按 5 时撤回）
            DECISION_CONFIRM_AUTO,
            DONE_SCRIPT,          # 汇报照常
        ]
        assert _aborts(rig, mark) == [YIELD, "已经决定（auto）"]
        assert _frames_of(rig, OLD_SCRIPT, mark) < 200, "重听停在半路"
        assert rig.frames_between(_script(request)) < 200, "请求停在半路"
        assert rig.frames_between(DONE_SCRIPT) == 200, "汇报完整念完"
        assert rig.tasks.marked == ["t0", "t1"], "过时的请求不销账；汇报念完销一次"
        await rig.stop()


# ── 几种组合 ─────────────────────────────────────────────────────────


class TestHigherInterruptsLower:
    async def test_report_arriving_during_repeat_drops_the_repeat(self):
        """重听中来汇报：重听停、丢掉，汇报念完之后不再接着念重听。"""
        rig = Rig()
        await rig.start()
        await _with_memo(rig)
        mark = rig.mark()
        rig.press("0")
        await _speaking(rig, OLD_SCRIPT)
        await rig.read_report(rig.item("done", task_id="t1", text=DONE))
        await rig.quiet()
        assert rig.says_since(mark) == [OLD_SCRIPT, DONE_SCRIPT]
        assert _aborts(rig, mark) == [YIELD]
        assert rig.tasks.marked == ["t0", "t1"]
        await rig.stop()

    async def test_report_arriving_during_progress_drops_the_progress(self):
        rig = Rig()
        _running(rig)
        await rig.start()
        rig.press("3")
        await _speaking(rig, RUNNING)
        await rig.read_report(rig.item("done", task_id="t2", text=DONE))
        await rig.quiet()
        assert rig.says() == [RUNNING, DONE_SCRIPT]
        assert _aborts(rig) == [YIELD]
        await rig.stop()

    async def test_request_arriving_during_repeat_drops_the_repeat(self):
        rig = Rig()
        await rig.start()
        await _with_memo(rig)
        mark = rig.mark()
        rig.press("0")
        await _speaking(rig, OLD_SCRIPT)
        request = _request(rig)
        await rig.read_report(request)
        await rig.quiet()
        assert rig.says_since(mark) == [OLD_SCRIPT, _script(request)]
        assert _aborts(rig, mark) == [YIELD]
        await rig.stop()

    async def test_pressing_1_during_progress_confirms_at_once_and_drops_the_progress(self):
        """进度（在干活）念着按 1，挂着一条请求：批了，确认句当场打断进度，进度丢掉。"""
        rig = Rig()
        _running(rig, task_id="t2")
        _request(rig, task_id="t1")
        await rig.start()
        rig.press("3")
        await _speaking(rig, RUNNING)
        rig.press("1")
        await rig.quiet()
        assert rig.tasks.approved == ["t1"]
        assert rig.says() == [RUNNING, DECISION_CONFIRM_ALLOW]
        assert _aborts(rig) == [YIELD]
        assert rig.frames_between(RUNNING) < 200
        await rig.stop()

    async def test_pressing_5_during_a_report_confirms_then_rereads_the_report(self):
        """汇报念着按 5（没有挂着的请求）：确认句插进来，汇报不丢，从头再念一遍、念完才销账。"""
        rig = _with_auto(Rig())
        await rig.start()
        reading = asyncio.create_task(rig.read_report(rig.item("done", task_id="t1", text=DONE)))
        await _speaking(rig, DONE_SCRIPT)
        rig.press("5")
        await reading
        await rig.quiet()
        assert rig.says() == [DONE_SCRIPT, AUTO_ON_REPLY, DONE_SCRIPT]
        assert _aborts(rig) == [YIELD]
        assert rig.tasks.marked == ["t1"], "只在完整念完那一遍之后销账一次"
        assert rig.frames_between(AUTO_ON_REPLY) > 0
        await rig.stop()

    async def test_pressing_1_during_a_report_confirms_then_rereads_the_report(self):
        """汇报念着，挂着一条批准请求：按 1 当场批准（2026-10-12 D1）——用户刚做的决定
        不该被一段跟它无关的汇报拖住。确认句打断汇报，汇报不丢，从头再念一遍。"""
        rig = Rig()
        _request(rig, task_id="t1")
        await rig.start()
        reading = asyncio.create_task(rig.read_report(rig.item("done", task_id="t2", text=DONE)))
        await _speaking(rig, DONE_SCRIPT)
        rig.press("1")
        await reading
        await rig.quiet()
        assert rig.tasks.approved == ["t1"], "当场批准，不等汇报念完"
        assert rig.says() == [DONE_SCRIPT, DECISION_CONFIRM_ALLOW, DONE_SCRIPT]
        assert _aborts(rig) == [YIELD]
        assert rig.tasks.marked == ["t2"], "只在完整念完那一遍之后销账一次"
        await rig.stop()

    async def test_pressing_2_during_a_report_confirms_then_rereads_the_report(self):
        """同上，按 2：当场否决，确认句打断汇报，汇报从头再念一遍。"""
        rig = Rig()
        _request(rig, task_id="t1")
        await rig.start()
        reading = asyncio.create_task(rig.read_report(rig.item("done", task_id="t2", text=DONE)))
        await _speaking(rig, DONE_SCRIPT)
        rig.press("2")
        await reading
        await rig.quiet()
        assert rig.tasks.denied == ["t1"], "当场否决，不等汇报念完"
        assert rig.says() == [DONE_SCRIPT, DECISION_CONFIRM_DENY, DONE_SCRIPT]
        assert _aborts(rig) == [YIELD]
        assert rig.tasks.marked == ["t2"]
        await rig.stop()

    async def test_request_event_during_a_report_makes_the_report_yield(self):
        """汇报念着，一条「要你批准」到了：汇报停、交还分发器（不销账），先念请求，再从头念汇报。"""
        rig = Rig()
        await rig.start()
        done = rig.item("done", task_id="t2", text=DONE)
        reading = asyncio.create_task(rig.read_report(done))
        await _speaking(rig, DONE_SCRIPT)
        request = _request(rig, task_id="t1")
        await rig.event(id="t1", status="needs_confirm", announcement=REQUEST, announced=False)
        with pytest.raises(ReportYielded):
            await reading
        assert rig.tasks.marked == [], "让位的汇报没销账"
        await rig.read_report(request)   # 分发器下一轮：请求排在前面
        await rig.read_report(done)      # 再把汇报从头念一遍
        await rig.quiet()
        assert rig.says() == [DONE_SCRIPT, _script(request), DONE_SCRIPT]
        assert _aborts(rig) == [YIELD]
        assert rig.tasks.marked == ["t1", "t2"]
        await rig.stop()


class TestLowerWaitsForHigher:
    async def test_pressing_0_during_a_report_restarts_that_report(self):
        """汇报中按 0：重听的就是正在念的这条——从头重念它，不另排一遍（第九轮规则不变）。"""
        rig = Rig()
        await rig.start()
        reading = asyncio.create_task(rig.read_report(rig.item("done", task_id="t1", text=DONE)))
        await _speaking(rig, DONE_SCRIPT)
        rig.press("0")
        await reading
        await rig.quiet()
        assert rig.says() == [DONE_SCRIPT, DONE_SCRIPT]
        assert _aborts(rig) == ["重听，从头念"]
        assert rig.tasks.marked == ["t1"]
        await rig.stop()

    async def test_a_report_waits_for_a_confirmation_being_read(self):
        """确认句念着时来了汇报：汇报排队，不打断确认。"""
        rig = Rig()
        _request(rig, task_id="t1")
        await rig.start()
        rig.press("1")
        await _speaking(rig, DECISION_CONFIRM_ALLOW, frames=1)
        await rig.read_report(rig.item("done", task_id="t2", text=DONE))
        await rig.quiet()
        assert rig.says() == [DECISION_CONFIRM_ALLOW, DONE_SCRIPT]
        assert _aborts(rig) == []
        await rig.stop()

    async def test_repeat_pressed_during_a_request_waits_behind_it(self):
        """请求念着时按 3：进度排在请求后面（低优先级排队等）。"""
        rig = Rig()
        _running(rig, task_id="t2")
        await rig.start()
        request = _request(rig)
        reading = asyncio.create_task(rig.read_report(request))
        await _speaking(rig, _script(request))
        rig.press("3")
        await reading
        await rig.quiet()
        assert rig.says() == [_script(request), RUNNING]
        assert _aborts(rig) == []
        await rig.stop()

    async def test_pressing_1_during_a_report_with_nothing_pending_waits_behind_it(self):
        """汇报念着，没有挂着的请求：按 1 当场处理（照查一次），但回话是普通回话
        （没做成决定），排在汇报后面念，不打断（2026-10-12 D1 的另一半）。"""
        rig = Rig()
        await rig.start()
        reading = asyncio.create_task(rig.read_report(rig.item("done", task_id="t1", text=DONE)))
        await _speaking(rig, DONE_SCRIPT)
        rig.press("1")
        await reading
        await rig.quiet()
        assert rig.says() == [DONE_SCRIPT, NOTHING_PENDING]
        assert _aborts(rig) == [], "普通回话不打断汇报"
        assert rig.tasks.approved == []
        assert rig.tasks.marked == ["t1"]
        await rig.stop()

    async def test_two_reports_queue_in_arrival_order(self):
        """同一档排队：先到的先念，不互相打断。"""
        rig = Rig()
        await rig.start()
        first = asyncio.create_task(rig.read_report(rig.item("done", task_id="t1", text=OLD)))
        await _speaking(rig, OLD_SCRIPT)
        second = asyncio.create_task(rig.read_report(rig.item("done", task_id="t2", text=DONE)))
        await asyncio.gather(first, second)
        await rig.quiet()
        assert rig.says() == [OLD_SCRIPT, DONE_SCRIPT]
        assert _aborts(rig) == []
        await rig.stop()


class TestDtmfReplyPriority:
    async def test_decisions_and_key_5_come_back_as_urgent(self):
        rig = _with_auto(Rig())
        _request(rig, task_id="t1")
        await rig.start()
        handler = rig.session._dtmf_handler
        reply = await handler("1")
        assert isinstance(reply, Urgent) and reply == DECISION_CONFIRM_ALLOW
        reply = await handler("5")
        assert isinstance(reply, Urgent) and reply == AUTO_ON_REPLY
        reply = await handler("2")  # 没有挂着的请求：一般回话
        assert reply and not isinstance(reply, Urgent)
        await rig.stop()


# ── 分发器：请求排在汇报前面；让位的汇报不进冷却 ──────────────────────


class _Tasks:
    def __init__(self, pending):
        self.pending = list(pending)
        self.marked: list[str] = []

    async def pending_announcements(self):
        return list(self.pending)

    async def claim_announcement(self, task_id, *, owner, ttl=90.0, preempt=False):
        return True

    async def mark_announced(self, task_id, *, status=None):
        self.marked.append(task_id)
        self.pending = [p for p in self.pending if p.task_id != task_id]


class _Channel:
    name = "ws"

    def __init__(self, tasks: _Tasks, *, yield_first: str | None = None) -> None:
        self.tasks = tasks
        self.read: list[str] = []
        self._yield_first = yield_first

    async def ready(self) -> bool:
        return True

    def wants(self, item) -> bool:
        return True

    async def notify(self, item) -> bool:
        self.read.append(item.task_id)
        if item.task_id == self._yield_first:
            self._yield_first = None
            raise ReportYielded(item)
        await self.tasks.mark_announced(item.task_id)
        return True


def _ann(task_id: str, status: str) -> PendingAnnouncement:
    return PendingAnnouncement(
        task_id=task_id, status=status, announcement="稿子。", instruction="活", agent_session_id="s1"
    )


class TestDispatcherOrder:
    async def test_requests_go_before_reports(self):
        tasks = _Tasks([_ann("t-done", "done"), _ann("t-req", "needs_confirm"), _ann("t-err", "failed")])
        channel = _Channel(tasks)
        dispatcher = AnnouncementDispatcher(tasks, [channel], cooldown=120.0)
        for _ in range(3):
            await dispatcher.run_once()
        assert channel.read == ["t-req", "t-done", "t-err"]

    async def test_a_yielded_report_is_read_again_right_after_the_request(self):
        tasks = _Tasks([_ann("t-done", "done")])
        channel = _Channel(tasks, yield_first="t-done")
        dispatcher = AnnouncementDispatcher(tasks, [channel], cooldown=120.0)
        assert await dispatcher.run_once() == 0  # 汇报让位
        tasks.pending.append(_ann("t-req", "needs_confirm"))  # 请求进了队列
        assert await dispatcher.run_once() == 1
        assert await dispatcher.run_once() == 1, "让位的汇报不进 120 秒冷却"
        assert channel.read == ["t-done", "t-req", "t-done"]
        assert tasks.marked == ["t-req", "t-done"]


# ── 话筒本身 ─────────────────────────────────────────────────────────


class TestSpeechFloor:
    def test_the_table(self):
        P = SpeechPriority
        assert preempts(P.CONFIRM, P.RECALL)
        assert preempts(P.CONFIRM, P.REPORT)
        assert preempts(P.CONFIRM, P.REQUEST)
        assert preempts(P.REQUEST, P.REPORT)
        assert preempts(P.REQUEST, P.RECALL)
        assert preempts(P.REPORT, P.RECALL)
        assert not preempts(P.RECALL, P.REPORT)
        assert not preempts(P.REPORT, P.REQUEST)
        assert not preempts(P.REPLY, P.RECALL), "一般回话不打断任何人"
        assert all(not preempts(p, P.CONFIRM) for p in P), "谁也不打断确认句"
        assert all(not preempts(p, P.REPLY) for p in P)
        assert set(PREEMPTS) == set(P)

    async def test_waiters_go_by_priority_then_arrival(self):
        floor = SpeechFloor()
        order: list[str] = []
        first = await floor.acquire(SpeechPriority.REPLY, "first")

        async def take(priority, label):
            async with floor.turn(priority, label):
                order.append(label)

        tasks = [
            asyncio.create_task(take(SpeechPriority.RECALL, "recall")),
            asyncio.create_task(take(SpeechPriority.REPORT, "report-a")),
            asyncio.create_task(take(SpeechPriority.CONFIRM, "confirm")),
            asyncio.create_task(take(SpeechPriority.REPORT, "report-b")),
        ]
        await _settle(5)
        assert not first.preempted.is_set(), "回话不被打断"
        floor.release(first)
        await asyncio.gather(*tasks)
        assert order == ["confirm", "report-a", "report-b", "recall"]
        assert not floor.locked()

    async def test_a_higher_newcomer_flags_the_holder(self):
        floor = SpeechFloor()
        seen = []
        floor._on_preempt = lambda turn, by: seen.append((turn.label, by))
        holder = await floor.acquire(SpeechPriority.RECALL, "recall")
        waiter = asyncio.create_task(floor.acquire(SpeechPriority.REPORT, "report"))
        await _settle(2)
        assert holder.preempted.is_set() and holder.preempted_by is SpeechPriority.REPORT
        assert seen == [("recall", SpeechPriority.REPORT)]
        floor.release(holder)
        turn = await waiter
        assert floor.holder is turn
        floor.release(turn)

    async def test_a_cancelled_waiter_leaves_the_queue(self):
        floor = SpeechFloor()
        holder = await floor.acquire(SpeechPriority.REPORT)
        waiter = asyncio.create_task(floor.acquire(SpeechPriority.CONFIRM))
        await _settle(2)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        floor.release(holder)
        assert not floor.locked()
