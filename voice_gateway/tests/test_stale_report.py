# SPDX-License-Identifier: AGPL-3.0-only
"""过时的播报要撤回（2026-09-29）。

真机：「要你批准」念到一半，用户在屏幕上点了批准——那句照样念完；念完之后门按
「那一刻」的状态重算，落到「在听你说」，几秒后才冒出下一条汇报。

要守住的时序：

1. 决定一到，正在念的那条请求**立刻停**（网关不再下发，App 那边的缓冲也清掉：
   ``say_abort`` 在 ``say_end`` 之前）；还没开念的**一个字都不念**。
2. **紧跟**一句决定确认（同一把播放锁里，别的话插不进来）。
3. 然后按会话的真实状态走：接着干活 → ``working``；马上有汇报 → 念汇报；
   中间**不出现** ``listening``。
4. 排着队的别的汇报不受影响，照常念完、照常销账。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from test_session import FakeTts, ScriptedAsr, ScriptedTransport, _session
from test_session_call import FakeCallVad, _settle
from test_ws_server import FakeServerConn, FakeTasks

from voice_gateway.announcer import AnnouncementDispatcher
from voice_gateway.dialog import (
    DECISION_CONFIRM_ALLOW,
    DECISION_CONFIRM_AUTO,
    DECISION_CONFIRM_DENY,
    DECISION_CONFIRM_GENERIC,
    DecisionMade,
)
from voice_gateway.session import ReportTopic
from voice_gateway.taskclient import PendingAnnouncement, ServerEvent, SpokenReply
from voice_gateway.transport import CallStart, DtmfIn, TalkInterrupt
from voice_gateway.ws_server import (
    AppClient,
    DecisionFeedback,
    WsConnection,
    wakes_dispatcher,
)

REQUEST = "任务需要你确认才能继续。执行命令 mkdir demo，要我继续吗？"
DONE = "目录建好了。汇报完毕。"


class Timeline:
    """把帧、字幕、状态按发生的先后记成一条线。"""

    def __init__(self) -> None:
        self.items: list[tuple] = []

    def hooks(self) -> dict:
        async def say_start(text):
            self.items.append(("say_start", text))

        async def say_end():
            self.items.append(("say_end",))

        async def say_abort(reason):
            self.items.append(("say_abort", reason))

        async def call_state(active, phase):
            self.items.append(("phase", phase))

        return {
            "on_say_start": say_start,
            "on_say_end": say_end,
            "on_say_abort": say_abort,
            "on_call_state": call_state,
        }

    def kinds(self) -> list[str]:
        return [item[0] for item in self.items]

    def phases(self) -> list[str]:
        return [item[1] for item in self.items if item[0] == "phase"]


class TimelineTransport(ScriptedTransport):
    def __init__(self, timeline: Timeline) -> None:
        super().__init__()
        self._timeline = timeline

    async def send_frame(self, pcm_frame: bytes) -> None:
        await super().send_frame(pcm_frame)
        self._timeline.items.append(("frame",))


class LongTts(FakeTts):
    """一句话念很久（好让决定能落在「念到一半」），确认句很短。"""

    def __init__(self, long_frames: int = 300, short_frames: int = 4) -> None:
        super().__init__()
        self._long = long_frames
        self._short = short_frames

    async def synthesize(self, text: str):
        self.spoken.append(text)
        frames = self._short if text.startswith("好，") else self._long
        for _ in range(frames):
            yield b"\x33" * 320
            await asyncio.sleep(0)


async def _until(predicate, limit: int = 2000) -> None:
    """最多等 ``limit`` 圈、每圈睡 1 毫秒——并且至少等满 ``limit`` 毫秒的墙上时钟。

    只数圈数在 Windows 上不够：CPython 3.12 的单调时钟 15.6 毫秒才跳一格，事件循环把
    一格之内到点的定时器当场就跑，``sleep(0.001)`` 常常一眨眼就回来，2000 圈远不到 2 秒。
    """
    deadline = time.monotonic() + limit / 1000
    spins = 0
    # 圈数另设上限，只防有人把 time.monotonic 冻住时死等
    while spins < limit or (time.monotonic() < deadline and spins < 1000 * limit):
        if predicate():
            return
        await asyncio.sleep(0.001)
        spins += 1
    if predicate():
        return
    raise AssertionError("条件没有成立")


def _frames_of(timeline: Timeline, text: str) -> int:
    """某一句 say_start 之后、下一个 say_end 之前推了几帧。"""
    count, inside = 0, False
    for item in timeline.items:
        if item[0] == "say_start":
            inside = item[1] == text
        elif item[0] == "say_end":
            if inside:
                return count
        elif item[0] == "frame" and inside:
            count += 1
    return count


def _plain_session(timeline: Timeline, tts=None, **kw):
    conn = TimelineTransport(timeline)
    hooks = timeline.hooks()
    hooks.pop("on_call_state")
    return _session(conn, tts=tts or LongTts(), vad=None, greeting="", **hooks, **kw)


class TestRetractWhileSpeaking:
    async def test_decision_mid_sentence_stops_it_and_confirms_right_after(self):
        tl = Timeline()
        tts = LongTts()
        session = _plain_session(tl, tts)
        marked: list[int] = []

        async def mark():
            marked.append(1)

        topic = ReportTopic("t1", "needs_confirm", "s1")
        report = asyncio.create_task(session.report(REQUEST, mark, topic=topic))
        await _until(lambda: tl.kinds().count("frame") >= 5)

        assert session.retract(task_id="t1", confirmation=DECISION_CONFIRM_ALLOW)
        await report

        assert tts.spoken == [REQUEST, DECISION_CONFIRM_ALLOW]
        assert _frames_of(tl, REQUEST) < 300, "决定一到就停，不念完"
        kinds = tl.kinds()
        abort = kinds.index("say_abort")
        # 作废在 say_end 之前到：App 先清缓冲，再收尾这一句
        assert kinds[abort + 1] == "say_end"
        # 紧跟确认：作废和确认之间没有任何帧、没有别的话
        assert tl.items[abort + 2] == ("say_start", DECISION_CONFIRM_ALLOW)
        assert _frames_of(tl, DECISION_CONFIRM_ALLOW) == 4, "确认句完整念完"
        assert marked == [], "过时的那一轮不销账"

    async def test_decision_while_waiting_for_the_first_tts_byte(self):
        """合成还卡在首包上：不等它，直接取消这次合成，确认句马上跟上。"""

        class StuckTts(LongTts):
            def __init__(self):
                super().__init__()
                self.released = asyncio.Event()
                self.closed = False

            async def synthesize(self, text):
                if text == REQUEST:
                    self.spoken.append(text)
                    try:
                        await self.released.wait()
                        yield b"\x33" * 320
                    finally:
                        self.closed = True
                    return
                async for chunk in super().synthesize(text):
                    yield chunk

        tl = Timeline()
        tts = StuckTts()
        session = _plain_session(tl, tts)
        topic = ReportTopic("t1", "needs_confirm", "s1")
        report = asyncio.create_task(session.report(REQUEST, None, topic=topic))
        await _until(lambda: ("say_start", REQUEST) in tl.items)
        session.retract(task_id="t1", confirmation=DECISION_CONFIRM_ALLOW)
        await asyncio.wait_for(report, 1.0)
        assert tts.spoken == [REQUEST, DECISION_CONFIRM_ALLOW]
        assert tts.closed, "那次合成被关掉了，不在后台接着要字"
        assert _frames_of(tl, REQUEST) == 0

    async def test_decided_before_the_first_word_nothing_is_said(self):
        tl = Timeline()
        tts = LongTts()
        session = _plain_session(tl, tts)
        topic = ReportTopic("t1", "needs_confirm", "s1")
        session.track_report(topic)
        # 自动模式早开着 / 手快：登记之后、开念之前就决定了
        session.retract(task_id="t1", confirmation=DECISION_CONFIRM_AUTO)
        await session.report(REQUEST, None, topic=topic)

        assert tts.spoken == [DECISION_CONFIRM_AUTO], "那条请求一个字都不念"
        assert ("say_start", REQUEST) not in tl.items
        assert "say_abort" not in tl.kinds(), "没开念，也就没有要清的缓冲"

    async def test_silent_retraction_says_nothing_more(self):
        """按住打断：请求作废，但不念确认——用户正拿着话筒。"""
        tl = Timeline()
        tts = LongTts()
        session = _plain_session(tl, tts)
        topic = ReportTopic("t1", "needs_confirm", "s1")
        report = asyncio.create_task(session.report(REQUEST, None, topic=topic))
        await _until(lambda: tl.kinds().count("frame") >= 3)
        session.retract(task_id="t1", confirmation=None, reason="按住打断")
        await report
        assert tts.spoken == [REQUEST]
        assert "say_abort" in tl.kinds()

    async def test_other_queued_reports_are_not_touched(self):
        tl = Timeline()
        tts = LongTts(long_frames=40)
        session = _plain_session(tl, tts)
        marks: list[str] = []

        async def mark_req():
            marks.append("req")

        async def mark_done():
            marks.append("done")

        req = asyncio.create_task(
            session.report(REQUEST, mark_req, topic=ReportTopic("t1", "needs_confirm", "s1"))
        )
        await _until(lambda: tl.kinds().count("frame") >= 3)
        done = asyncio.create_task(
            session.report(DONE, mark_done, topic=ReportTopic("t2", "done", "s1"))
        )
        await asyncio.sleep(0)
        session.retract(task_id="t1", confirmation=DECISION_CONFIRM_ALLOW)
        await asyncio.gather(req, done)

        assert tts.spoken == [REQUEST, DECISION_CONFIRM_ALLOW, DONE], "确认排在被打断的后面、下一条前面"
        assert _frames_of(tl, DONE) == 40, "排着的汇报一帧不少"
        assert marks == ["done"]

    async def test_a_generic_confirmation_is_upgraded_if_not_started(self):
        """老 task-server 先报「会话不在等了」（只能说笼统的），本连接的准确决定紧跟着到。"""
        tl = Timeline()
        tts = LongTts()
        session = _plain_session(tl, tts)
        topic = ReportTopic("t1", "needs_confirm", "s1")
        report = asyncio.create_task(session.report(REQUEST, None, topic=topic))
        await _until(lambda: tl.kinds().count("frame") >= 3)
        session.retract(session_id="s1", confirmation=DECISION_CONFIRM_GENERIC, generic=True)
        assert session.retract(task_id="t1", confirmation=DECISION_CONFIRM_ALLOW), "还没念，接下"
        await report
        assert tts.spoken == [REQUEST, DECISION_CONFIRM_ALLOW]


def _call(timeline: Timeline, agent: dict, tts=None, **kw):
    conn = TimelineTransport(timeline)
    session = _session(
        conn,
        asr=ScriptedAsr(),
        tts=tts or LongTts(),
        vad=None,
        greeting="",
        ptt_endpoint_seconds=0.01,
        call_vad_factory=FakeCallVad,
        call_greeting="",
        call_hangover_ms=100,
        call_preroll_ms=60,
        call_unmute_guard_ms=0,
        agent_state=lambda: agent["status"],
        **timeline.hooks(),
        **kw,
    )
    return session, conn


def _after_first_speaking(phases: list[str]) -> list[str]:
    return phases[phases.index("speaking"):]


async def _playout_done(session) -> None:
    """等手机那头（估计的）也播完：念完之后状态栏要等它才从「在说」换走
    （2026-09-29）。测试里一帧 1ms，节拍器最多提前 0.1 秒，等 0.15 秒足够。"""
    await asyncio.sleep(max(0.0, session.player.playout_remaining()) + 0.05)


class TestPhasesAfterTheDecision:
    async def test_approved_and_back_to_work_never_says_listening(self):
        tl, agent = Timeline(), {"status": "waiting"}
        session, conn = _call(tl, agent)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        topic = ReportTopic("t1", "needs_confirm", "s1")
        report = asyncio.create_task(session.report(REQUEST, None, topic=topic))
        await _until(lambda: tl.kinds().count("frame") >= 5)

        # task-server：批准 → 任务接着跑
        agent["status"] = "running"
        await session.agent_state_changed()
        session.retract(task_id="t1", confirmation=DECISION_CONFIRM_ALLOW)
        await report
        await _playout_done(session)

        tail = _after_first_speaking(tl.phases())
        assert "listening" not in tail
        assert tail[-1] == "working"
        conn.close()
        await run

    async def test_done_right_away_goes_straight_to_the_report(self):
        tl, agent = Timeline(), {"status": "waiting"}
        session, conn = _call(tl, agent)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        report = asyncio.create_task(
            session.report(REQUEST, None, topic=ReportTopic("t1", "needs_confirm", "s1"))
        )
        await _until(lambda: tl.kinds().count("frame") >= 5)

        # 批准之后这条命令一眨眼就跑完了：task 事件（done）先到，会话随后 idle
        session.retract(task_id="t1", confirmation=DECISION_CONFIRM_ALLOW)
        await session.expect_report("t1")
        agent["status"] = "idle"
        await session.agent_state_changed()
        await report
        # 分发器被叫醒，下一条就是这件事的汇报
        await session.report(DONE, None, topic=ReportTopic("t1", "done", "s1"))
        await _playout_done(session)

        tail = _after_first_speaking(tl.phases())
        before_done = tail[: len(tail) - 1]
        assert "listening" not in before_done, f"汇报之前闪了「在听」：{tail}"
        assert tail[-1] == "listening", "汇报念完、真的空闲了才开门"
        assert ("say_start", DONE) in tl.items
        conn.close()
        await run

    async def test_denied_goes_straight_to_listening(self):
        """拒绝 = 任务终止（2026-09-29）：确认句念完直接「在听你说」，不经过「在干活」。

        task-server 在拒绝那一刻就推 task cancelled（decision=deny）、紧跟会话 idle。
        """
        tl, agent = Timeline(), {"status": "waiting"}
        session, conn = _call(tl, agent)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        report = asyncio.create_task(
            session.report(REQUEST, None, topic=ReportTopic("t1", "needs_confirm", "s1"))
        )
        await _until(lambda: tl.kinds().count("frame") >= 5)

        session.retract(task_id="t1", confirmation=DECISION_CONFIRM_DENY)
        agent["status"] = "idle"
        await session.agent_state_changed()
        await report
        await _playout_done(session)

        said = [i[1] for i in tl.items if i[0] == "say_start"]
        assert said[-1] == DECISION_CONFIRM_DENY == "好，不做了，等你的新指令。"
        tail = _after_first_speaking(tl.phases())
        assert "working" not in tail, f"拒绝之后不许回到「在干活」：{tail}"
        assert tail[-1] == "listening"
        conn.close()
        await run

    async def test_expectation_that_never_comes_lets_go(self):
        tl, agent = Timeline(), {"status": "idle"}
        session, conn = _call(tl, agent)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        await session.expect_report("t9", within=0.05)
        assert tl.phases()[-1] == "thinking"
        await asyncio.sleep(0.12)
        assert tl.phases()[-1] == "listening", "等不来就放开，别把门一直关着"
        conn.close()
        await run


class TestKeysDuringADecisionRequest:
    async def test_a_key_is_handled_at_once_not_after_the_sentence(self):
        tl = Timeline()
        handled_at: list[int] = []

        async def dtmf(digit):
            handled_at.append(tl.kinds().count("frame"))
            return None

        session = _plain_session(tl, dtmf_handler=dtmf)
        report = asyncio.create_task(
            session.report(REQUEST, None, topic=ReportTopic("t1", "needs_confirm", "s1"))
        )
        await _until(lambda: tl.kinds().count("frame") >= 5)
        await session.on_dtmf("1")
        assert handled_at and handled_at[0] < 300, "按 1 当场处理，不押到念完"
        session.retract(task_id="t1", confirmation=DECISION_CONFIRM_ALLOW)
        await report

    async def test_talk_interrupt_drops_the_request_without_a_confirmation(self):
        tl, agent = Timeline(), {"status": "waiting"}
        stopped: list[int] = []

        async def on_interrupt():
            stopped.append(1)

        tts = LongTts()
        session, conn = _call(tl, agent, tts=tts, on_interrupt=on_interrupt)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        report = asyncio.create_task(
            session.report(REQUEST, None, topic=ReportTopic("t1", "needs_confirm", "s1"))
        )
        await _until(lambda: tl.kinds().count("frame") >= 5)
        conn.push(TalkInterrupt())
        await report
        assert tts.spoken == [REQUEST], "按住打断：不念确认"
        assert stopped == [1]
        conn.close()
        await run


# ── ws_server：事件、按钮、拨号键怎么接到撤回上 ─────────────────


def _item(status="needs_confirm", task_id="t1", text=REQUEST) -> PendingAnnouncement:
    return PendingAnnouncement(
        task_id=task_id,
        status=status,
        announcement=text,
        instruction="建个目录",
        agent_session_id="s1",
    )


class DecisionTasks(FakeTasks):
    def __init__(self) -> None:
        super().__init__()
        self.fresh: dict[str, PendingAnnouncement] = {}

    async def get_task(self, task_id):
        return self.fresh[task_id]

    async def decide_permission(self, request_id, decision):
        await super().decide_permission(request_id, decision)
        return SpokenReply(spoken="好的，我继续做，完成之后回拨给你。", task_id="t1")


def _wired(tts=None, *, in_call=False):
    fake = FakeServerConn()
    conn = WsConnection(fake)
    tasks = DecisionTasks()
    client = AppClient(conn, tasks)
    tl = Timeline()
    hooks = tl.hooks()
    hooks.pop("on_call_state")

    async def abort(reason):
        tl.items.append(("say_abort", reason))
        await conn.send_text("say_abort", reason=reason)

    hooks["on_say_abort"] = abort
    session = _session(TimelineTransport(tl), tts=tts or LongTts(), vad=None, greeting="", **hooks)
    if in_call:
        session._call_active = True
    feedback = DecisionFeedback(lambda: session, client)
    client.report_tracker = session
    client.on_report = session.report
    client.on_decision = feedback.on_decision
    client.agent_session_id = "s1"
    return client, session, tasks, tl, fake, feedback


class TestAppClientWiring:
    async def test_decided_before_it_starts_is_not_read_and_not_rung_elsewhere(self):
        client, session, tasks, tl, _fake, _fb = _wired()
        tasks.fresh["t1"] = _item(status="running")
        delivered = await client.play_report(_item())
        assert delivered is True, "对分发器说处理完了，别转去 Bark 推一条过时的请求"
        assert tasks.marked == []
        assert not any(k == "say_start" for k in tl.kinds())

    async def test_a_new_request_on_the_same_task_is_not_read_with_the_old_text(self):
        client, session, tasks, tl, _fake, _fb = _wired()
        tasks.fresh["t1"] = _item(text="执行命令 git commit，要我继续吗？")
        await client.play_report(_item())
        assert not any(k == "say_start" for k in tl.kinds())

    async def test_decision_event_mid_sentence(self):
        client, session, tasks, tl, fake, _fb = _wired()
        tasks.fresh["t1"] = _item()
        play = asyncio.create_task(client.play_report(_item()))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        await client.deliver(ServerEvent(seq=10, type="task", data={
            "id": "t1", "session_id": "s1", "status": "running", "decision": "allow",
        }))
        assert await play is True
        said = [i[1] for i in tl.items if i[0] == "say_start"]
        assert said[-1] == DECISION_CONFIRM_ALLOW
        types = [f["type"] for f in fake.text_frames]
        assert "say_abort" in types
        assert tasks.marked == []

    async def test_old_task_server_only_says_the_session_moved_on(self):
        client, session, tasks, tl, _fake, _fb = _wired()
        tasks.fresh["t1"] = _item()
        play = asyncio.create_task(client.play_report(_item()))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        await client.deliver(ServerEvent(seq=10, type="session", data={"id": "s1", "status": "running"}))
        await play
        said = [i[1] for i in tl.items if i[0] == "say_start"]
        assert said[-1] == DECISION_CONFIRM_GENERIC

    async def test_deny_event_mid_sentence_confirms_and_expects_nothing(self):
        """task-server 的拒绝事件：任务已经 cancelled、销过账——撤回、念确认，不等汇报。"""
        client, session, tasks, tl, fake, _fb = _wired()
        expected: list[str] = []

        async def expect(task_id):
            expected.append(task_id)

        client.on_report_expected = expect
        client.call_probe = lambda: True
        tasks.fresh["t1"] = _item()
        play = asyncio.create_task(client.play_report(_item()))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        await client.deliver(ServerEvent(seq=10, type="task", data={
            "id": "t1", "session_id": "s1", "status": "cancelled", "decision": "deny",
            "announcement": "好，不做了，等你的新指令。", "announced": True,
        }))
        await client.deliver(ServerEvent(seq=11, type="session", data={"id": "s1", "status": "idle"}))
        assert await play is True
        said = [i[1] for i in tl.items if i[0] == "say_start"]
        assert said == [said[0], DECISION_CONFIRM_DENY], f"请求 + 一句确认：{said}"
        assert expected == [], "拒绝收场不念汇报，别把门关着等"
        assert tasks.marked == []

    async def test_screen_button_mid_sentence_confirms_once(self):
        client, session, tasks, tl, _fake, _fb = _wired()
        tasks.fresh["t1"] = _item()
        play = asyncio.create_task(client.play_report(_item()))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        await client.handle_control({"type": "permission", "request_id": "r1", "decision": "allow"})
        # 同一个决定绕事件流回来
        await client.deliver(ServerEvent(seq=11, type="task", data={
            "id": "t1", "session_id": "s1", "status": "running", "decision": "allow",
        }))
        await play
        said = [i[1] for i in tl.items if i[0] == "say_start"]
        assert said == [
            said[0], DECISION_CONFIRM_ALLOW,
        ], f"请求 + 一句确认，不多：{said}"

    async def test_screen_button_in_a_call_after_the_request_was_read(self):
        client, session, tasks, tl, _fake, feedback = _wired(in_call=True)
        await client.handle_control({"type": "permission", "request_id": "r1", "decision": "allow"})
        await _until(lambda: ("say_end",) in tl.items)
        assert [i[1] for i in tl.items if i[0] == "say_start"] == [DECISION_CONFIRM_ALLOW]
        await feedback.aclose()

    async def test_screen_button_outside_a_call_stays_quiet_when_nothing_is_read(self):
        client, session, tasks, tl, _fake, _fb = _wired()
        await client.handle_control({"type": "permission", "request_id": "r1", "decision": "allow"})
        await asyncio.sleep(0.01)
        assert "say_start" not in tl.kinds()

    async def test_dtmf_reply_becomes_the_fixed_confirmation(self):
        client, session, tasks, tl, _fake, feedback = _wired()
        assert feedback.dtmf_reply("好的，我继续做，完成之后回拨给你。", DecisionMade("t1", "allow")) \
            == DECISION_CONFIRM_ALLOW
        assert feedback.dtmf_reply("进度……", None) == "进度……"
        tail = feedback.dtmf_reply("…", DecisionMade("t9", "deny", remaining=1))
        assert tail.startswith("好，不做了，等你的新指令。") and "还有 1 个等你处理" in tail

    async def test_dtmf_during_the_request_is_absorbed_by_it(self):
        client, session, tasks, tl, _fake, feedback = _wired()
        tasks.fresh["t1"] = _item()
        play = asyncio.create_task(client.play_report(_item()))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        assert feedback.dtmf_reply("…", DecisionMade("t1", "allow")) is None, "确认由那条请求紧跟着念"
        await play
        assert [i[1] for i in tl.items if i[0] == "say_start"][-1] == DECISION_CONFIRM_ALLOW

    async def test_done_event_in_a_call_holds_the_gate_for_the_report(self):
        client, *_ = _wired()
        expected: list[str] = []

        async def expect(task_id):
            expected.append(task_id)

        client.on_report_expected = expect
        client.call_probe = lambda: True
        client.on_report = lambda *a, **k: None
        await client.deliver(ServerEvent(seq=1, type="task", data={
            "id": "t1", "status": "done", "announcement": DONE, "announced": False,
        }))
        await client.deliver(ServerEvent(seq=2, type="task", data={
            "id": "t2", "status": "done", "announcement": "好的，停下了。", "announced": True,
        }))
        await client.deliver(ServerEvent(seq=3, type="task", data={
            "id": "t3", "status": "cancelled", "announcement": "好的，那件事就不做了。",
        }))
        assert expected == ["t1"]


class TestDispatcherWakesUp:
    async def test_poke_skips_the_wait(self):
        class Tasks:
            def __init__(self):
                self.polls = 0

            async def pending_announcements(self):
                self.polls += 1
                return []

        tasks = Tasks()
        dispatcher = AnnouncementDispatcher(tasks, [], poll_interval=30)
        runner = asyncio.create_task(dispatcher.run_forever())
        await _until(lambda: tasks.polls == 1)
        dispatcher.poke()
        await _until(lambda: tasks.polls == 2, limit=200)
        runner.cancel()

    def test_which_events_wake_it(self):
        assert wakes_dispatcher(ServerEvent(seq=1, type="task", data={"status": "done"}))
        assert wakes_dispatcher(ServerEvent(seq=1, type="task", data={"status": "needs_confirm"}))
        assert not wakes_dispatcher(ServerEvent(seq=1, type="task", data={"status": "running"}))
        assert not wakes_dispatcher(ServerEvent(seq=1, type="session", data={"status": "idle"}))


# ── DialogRouter：按键做成了决定，ws_server 拿它换确认句 ─────────


class RouterTasks:
    def __init__(self, auto_after: bool = True) -> None:
        self.waiting = True
        self.auto_after = auto_after

    async def pending_decision(self):
        from voice_gateway.taskclient import PendingDecision

        if not self.waiting:
            return None
        return PendingDecision(kind="confirm", task_id="t1", prompt=REQUEST, options=(), count=1)

    async def approve(self, task_id):
        self.waiting = False
        return SpokenReply(spoken="好的，我继续做，完成之后回拨给你。", task_id=task_id)

    async def deny(self, task_id):
        self.waiting = False
        return SpokenReply(spoken="好的，那个操作我不做，我看看还能怎么办。", task_id=task_id)

    async def toggle_auto(self):
        self.waiting = False
        return SpokenReply(spoken="自动批准已打开，顺便把等着的 1 个任务都放行了，完成之后回拨给你。")

    async def auto_enabled(self):
        return self.auto_after


class TestRouterRecordsTheDecision:
    async def test_key_1(self):
        from voice_gateway.dialog import DialogRouter

        router = DialogRouter(RouterTasks(), "app", voice_decisions=False)
        await router.handle_dtmf("1")
        assert router.take_decision() == DecisionMade("t1", "allow", 0)
        assert router.take_decision() is None, "取一次就清"

    async def test_key_2(self):
        from voice_gateway.dialog import DialogRouter

        router = DialogRouter(RouterTasks(), "app", voice_decisions=False)
        await router.handle_dtmf("2")
        assert router.take_decision() == DecisionMade("t1", "deny", 0)

    async def test_key_5_with_something_waiting(self):
        from voice_gateway.dialog import DialogRouter

        router = DialogRouter(RouterTasks(), "app", voice_decisions=False)
        await router.handle_dtmf("5")
        assert router.take_decision() == DecisionMade(None, "auto", 0)

    async def test_key_5_turning_auto_off_is_not_a_decision(self):
        from voice_gateway.dialog import DialogRouter

        router = DialogRouter(RouterTasks(auto_after=False), "app", voice_decisions=False)
        await router.handle_dtmf("5")
        assert router.take_decision() is None


class TestCancelledSay:
    """念到一半这句的任务被取消了（2026-11-08）：最常见的是「你好，我在」念着用户退出了
    会话页，ws_server 的 unbound() 取消问候任务。以前只停住了网关这头，App 缓冲里已经
    推过去的那几百毫秒照样放——退出去了还听得见。现在和撤回一个待遇：发 say_abort。"""

    async def test_cancel_mid_sentence_aborts_the_buffered_audio(self):
        tl = Timeline()
        session = _plain_session(tl, LongTts())
        greeting = asyncio.create_task(session.say("你好，我在。有什么要我做的？"))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        greeting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await greeting
        kinds = tl.kinds()
        assert "say_abort" in kinds, "取消了也得叫 App 清掉缓冲"
        # 作废在 say_end 之前到：App 先清缓冲，再收尾这一句
        assert kinds[kinds.index("say_abort") + 1] == "say_end"
        assert _frames_of(tl, "你好，我在。有什么要我做的？") < 300

    async def test_finished_sentence_is_not_aborted(self):
        tl = Timeline()
        session = _plain_session(tl, LongTts(long_frames=4))
        await session.say("你好，我在。")
        assert "say_abort" not in tl.kinds()
