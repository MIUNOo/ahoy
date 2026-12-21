# SPDX-License-Identifier: AGPL-3.0-only
"""按 3 听进度、按 0 重听：各种状态下的交互序列（2026-10-01 第九轮）。

用户原话：「接下来要确保其他按键的功能也是正常的，即进度和重听，要考虑各种边缘
情况」。规则表在决策记录第九轮；这里每条用例驱动真的 ``CallSession`` + ``AppClient``
+ ``DialogRouter`` + ``KeyDesk``（和 ``run_session`` 同一个 ``app_dtmf_handler``），
只把 task-server 和 TTS 换成假的，断言每一步：念了什么、念之前 / 念完门控和
``call_state``、有没有撤回、有没有调 TTS。
"""

from __future__ import annotations

import asyncio
import time

from test_session import ScriptedAsr, _session
from test_session_call import FakeCallVad, _settle
from test_stale_report import Timeline, TimelineTransport, _until
from test_ws_server import FakeServerConn
from test_ws_server import FakeTasks as WsFakeTasks

from voice_gateway.dialog import (
    APP_DECISION_HELP,
    DECISION_CONFIRM_ALLOW,
    DialogRouter,
    render_announcement,
)
from voice_gateway.recall import (
    NOTHING_TO_REPEAT,
    REPEAT_ALLOWED,
    REPEAT_HANDLED,
    KeyDesk,
    RecallBook,
)
from voice_gateway.session import LazySpeech
from voice_gateway.taskclient import (
    PendingAnnouncement,
    PendingDecision,
    ServerEvent,
    SessionProgress,
    SpokenReply,
    TaskServerError,
)
from voice_gateway.transport import CallEnd, CallStart, DtmfIn
from voice_gateway.tts_cache import is_fixed
from voice_gateway.ws_server import (
    AppClient,
    DecisionFeedback,
    WsConnection,
    WsTransport,
    app_dtmf_handler,
)

RUNNING = "正在做：把 README 改成中文。做了3 分钟。刚才在改文件 README.md。"
IDLE = "现在没有在做的事。"
REQUEST = "任务需要你确认才能继续。执行命令 rm -rf build，要我继续吗？"
DONE = "README 改好了，一共改了三段。"
# Rig.quiet 最多等几秒（墙上时钟）。安静了立刻返回，所以宽一点只在真出毛病时多等。
QUIET_TIMEOUT = 15.0


class CountingTts:
    """每合成一句记一笔（断言「没调 TTS」就看它）。确认句短，其余长。"""

    def __init__(self, long_frames: int = 200, short_frames: int = 4) -> None:
        self.spoken: list[str] = []
        self._long = long_frames
        self._short = short_frames

    async def synthesize(self, text: str):
        self.spoken.append(text)
        frames = self._short if text.startswith("好，") or is_fixed(text) else self._long
        for _ in range(frames):
            yield b"\x33" * 320
            await asyncio.sleep(0)


class DeskTasks(WsFakeTasks):
    """够 KeyDesk / DialogRouter / AppClient 用的假 task-server。"""

    def __init__(self) -> None:
        super().__init__()
        # agent 会话 → 进度
        self.progress: dict[str, SessionProgress] = {
            "s1": SessionProgress(spoken=IDLE, state="idle"),
            "s2": SessionProgress(spoken="正在做：B 会话的活。", state="running", task_id="t9", status="running"),
        }
        self.progress_calls: list[tuple[str, int]] = []
        self.tasks: dict[str, PendingAnnouncement] = {}
        self.no_progress_endpoint = False
        self.clock = 0  # 「查进度发生在第几帧之后」
        self.frames = lambda: 0
        self.pending: PendingDecision | None = None
        self.approved: list[str] = []
        self.denied: list[str] = []

    async def session_progress(self, agent_session_id):
        self.progress_calls.append((agent_session_id, self.frames()))
        if self.no_progress_endpoint:
            raise TaskServerError("GET 返回 404：Not Found", status_code=404)
        return self.progress[agent_session_id]

    async def status(self):
        return SpokenReply(spoken="现在没有在跑的任务。")

    async def get_task(self, task_id):
        if task_id in self.tasks:
            return self.tasks[task_id]
        raise TaskServerError(f"没有任务 {task_id}", status_code=404)

    async def pending_decision(self):
        return self.pending

    async def approve(self, task_id):
        self.approved.append(task_id)
        self.pending = None
        return SpokenReply(spoken="好的，我继续做，完成之后回拨给你。", task_id=task_id)

    async def deny(self, task_id):
        self.denied.append(task_id)
        self.pending = None
        return SpokenReply(spoken="好的，不做了。", task_id=task_id)

    async def auto_enabled(self):
        return False


class Rig:
    """一条 App 连接：CallSession + AppClient + DialogRouter + KeyDesk，接线和 run_session 一样。"""

    def __init__(self, *, agent: str = "idle", tts=None, greeting: str = "", uplink_frames: int = 0):
        self.tl = Timeline()
        self.agent = {"status": agent}
        self.tts = tts or CountingTts()
        self.tasks = DeskTasks()
        self.fake = FakeServerConn()
        self.client = AppClient(WsConnection(self.fake), self.tasks)
        self.client.agent_session_id = "s1"
        self.client.agent_status = agent
        self.router = DialogRouter(self.tasks, "app", voice_decisions=False)
        self.router.agent_session_id = "s1"
        self.book = RecallBook()
        self.desk = KeyDesk(
            self.tasks, lambda: self.client.agent_session_id or self.router.agent_session_id, self.book
        )
        self.client.recall = self.desk
        self.router.progress_text = self.desk.progress_text
        self.conn = TimelineTransport(self.tl)
        handler: list = []
        self.session = _session(
            self.conn,
            asr=ScriptedAsr(),
            tts=self.tts,
            vad=None,
            greeting="",
            ptt_endpoint_seconds=0.01,
            call_vad_factory=FakeCallVad,
            call_greeting=greeting,
            call_hangover_ms=100,
            call_preroll_ms=60,
            call_unmute_guard_ms=0,
            call_uplink_ready_frames=uplink_frames,
            agent_state=lambda: self.agent["status"],
            dtmf_handler=lambda d: handler[0](d),
            lazy_digits=frozenset({"3", "0"}),
            **self.tl.hooks(),
        )
        self.feedback = DecisionFeedback(lambda: self.session, self.client, self.book)
        handler.append(
            app_dtmf_handler(self.router, lambda: self.session, self.client, self.feedback, self.desk)
        )
        self.client.report_tracker = self.session
        self.client.on_report = self.session.report
        self.client.on_decision = self.feedback.on_decision
        self.client.on_report_expected = self.session.expect_report
        self.client.on_task_status = self.session.retract_progress
        self.client.call_probe = lambda: self.session.call_active
        self.tasks.frames = lambda: self.tl.kinds().count("frame")
        self.run: asyncio.Task | None = None
        self.seq = 0

    async def start(self, *, call: bool = True, greet: bool = False) -> Rig:
        self.run = asyncio.create_task(self.session.run())
        if call:
            self.conn.push(CallStart(greet=greet))
        await _settle(20)
        return self

    async def stop(self) -> None:
        self.conn.close()
        assert self.run is not None
        await asyncio.wait_for(self.run, 3)

    def press(self, digit: str) -> None:
        """App 上按一下（屏幕按钮和通话拨号键都是这一帧 hotkey → DtmfIn）。"""
        self.conn.push(DtmfIn(digit))

    async def event(self, **data) -> None:
        self.seq += 1
        await self.client.deliver(ServerEvent(seq=self.seq, type="task", data=data))

    def says(self) -> list[str]:
        return [item[1] for item in self.tl.items if item[0] == "say_start"]

    def mark(self) -> int:
        return len(self.tl.items)

    def says_since(self, mark: int) -> list[str]:
        return [item[1] for item in self.tl.items[mark:] if item[0] == "say_start"]

    def phases_since(self, mark: int) -> list[str]:
        return [item[1] for item in self.tl.items[mark:] if item[0] == "phase"]

    async def quiet(self) -> None:
        """等所有话念完、手机那头（估计的）也播完。

        按墙上时钟给期限，不按转了几圈：Windows 上 CPython 3.12 的单调时钟 15.6 毫秒才跳一格，
        事件循环把一格之内到点的定时器当场就跑，``sleep(0.002)`` 常常一眨眼就回来——
        3000 圈在 CI 上 0.2 秒就转完了，后一句还没念完就报「没安静下来」。
        """
        deadline = time.monotonic() + QUIET_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(0.002)
            if (
                not self.session._speaking.locked()
                and not self.session.player.is_playing
                and not self.session._lazy_queued
                and not [t for t in self.session._dtmf_tasks if not t.done()]
                and self.session.player.playout_remaining() == 0
                # 手机播完 + 保护期到头时补发状态的那个定时器也得跑完
                and (self.session._hold_recheck is None or self.session._hold_recheck.done())
            ):
                await asyncio.sleep(0.01)
                return
        raise AssertionError("一直没安静下来")

    def item(self, status: str, task_id: str = "t1", text: str = DONE) -> PendingAnnouncement:
        return PendingAnnouncement(
            task_id=task_id, status=status, announcement=text, instruction="改 README",
            agent_session_id="s1",
        )

    async def read_report(self, item: PendingAnnouncement) -> None:
        """分发器念一条汇报（play_report 前先把「现查」的那一份放好）。"""
        self.tasks.tasks[item.task_id] = item
        await self.client.play_report(item)

    def frames_between(self, text: str) -> int:
        count, inside = 0, False
        for entry in self.tl.items:
            if entry[0] == "say_start":
                inside = entry[1] == text
            elif entry[0] == "say_end":
                inside = False
            elif entry[0] == "frame" and inside:
                count += 1
        return count


def _running(rig: Rig, task_id: str = "t1") -> None:
    rig.agent["status"] = "running"
    rig.client.agent_status = "running"
    rig.tasks.progress["s1"] = SessionProgress(
        spoken=RUNNING, state="running", task_id=task_id, status="running"
    )


def _waiting(rig: Rig, task_id: str = "t1") -> None:
    rig.agent["status"] = "waiting"
    rig.client.agent_status = "waiting"
    rig.tasks.progress["s1"] = SessionProgress(
        spoken="在等你批准：执行命令 rm -rf build。", state="waiting", task_id=task_id,
        status="needs_confirm", waiting_kind="confirm",
    )


# ── 3 进度 ───────────────────────────────────────────────────────────────


class TestProgressByState:
    async def test_idle_says_the_fixed_sentence_and_the_gate_reopens(self):
        rig = await Rig().start()
        mark = rig.mark()
        rig.press("3")
        await rig.quiet()
        assert rig.says_since(mark) == [IDLE]
        assert is_fixed(IDLE), "空闲那句是固定句，走 TTS 缓存"
        assert rig.phases_since(mark)[0] == "speaking"
        assert rig.phases_since(mark)[-1] == "listening", "空闲：念完门开"
        assert rig.book.last("s1") is None, "「没在做事」不算有内容的播报，不进重听"
        await rig.stop()

    async def test_working_reads_progress_and_goes_back_to_working_never_listening(self):
        rig = Rig()
        _running(rig)
        await rig.start()
        mark = rig.mark()
        rig.press("3")
        await rig.quiet()
        assert rig.says_since(mark) == [RUNNING]
        phases = rig.phases_since(mark)
        assert phases[0] == "speaking"
        assert "listening" not in phases, "干活时按 3 不开门"
        assert phases[-1] == "working"
        assert rig.tasks.progress_calls == [("s1", rig.tasks.progress_calls[0][1])], "只问绑着的会话"
        await rig.stop()

    async def test_waiting_names_the_request_with_the_decision_keys(self):
        rig = Rig()
        _waiting(rig)
        await rig.start()
        rig.press("3")
        await rig.quiet()
        [said] = rig.says()
        assert said == f"在等你批准：执行命令 rm -rf build。 {APP_DECISION_HELP}"
        assert rig.tl.phases()[-1] == "waiting"
        await rig.stop()

    async def test_not_in_a_call_reads_in_the_app_without_call_state(self):
        rig = Rig()
        _running(rig)
        await rig.start(call=False)
        rig.press("3")
        await rig.quiet()
        assert rig.says() == [RUNNING]
        assert rig.tl.phases() == [], "按住说话模式：没有通话状态栏"
        await rig.stop()

    async def test_only_the_bound_session(self):
        """绑着 s1，有动静的是 s2：进度说 s1 的事，不说 s2 的。"""
        rig = await Rig().start()
        rig.press("3")
        await rig.quiet()
        assert rig.says() == [IDLE]
        assert [sid for sid, _ in rig.tasks.progress_calls] == ["s1"]
        # 换绑到 s2（App 进了另一个会话页）：按 3 说 s2
        rig.client.agent_session_id = "s2"
        rig.press("3")
        await rig.quiet()
        assert rig.says()[-1] == "正在做：B 会话的活。"
        await rig.stop()

    async def test_old_task_server_falls_back_to_the_global_status(self):
        rig = await Rig().start()
        rig.tasks.no_progress_endpoint = True
        rig.press("3")
        await rig.quiet()
        assert rig.says() == ["现在没有在跑的任务。"]
        await rig.stop()

    async def test_voice_asking_for_progress_uses_the_same_words(self):
        rig = Rig()
        _running(rig)
        assert await rig.router("现在进度怎么样了") == RUNNING


class TestProgressWhileSomethingIsBeingRead:
    async def test_pressed_during_a_report_it_waits_and_is_looked_up_afterwards(self):
        """念汇报时按 3：不打断，排在后面；进度是**念完汇报之后**才去查的。"""
        rig = Rig()
        _running(rig, task_id="t2")
        await rig.start()
        report = asyncio.create_task(rig.read_report(rig.item("done")))
        await _until(lambda: rig.tl.kinds().count("frame") >= 20)
        rig.press("3")
        await report
        await rig.quiet()
        assert rig.says() == [f"{DONE} 汇报完毕。", RUNNING]
        assert "say_abort" not in rig.tl.kinds(), "不打断汇报"
        frames_of_report = rig.frames_between(f"{DONE} 汇报完毕。")
        assert rig.tasks.progress_calls[0][1] >= frames_of_report, "现查：汇报念完才去问进度"
        await rig.stop()

    async def test_three_presses_during_a_report_read_progress_once(self):
        rig = Rig()
        _running(rig, task_id="t2")
        await rig.start()
        report = asyncio.create_task(rig.read_report(rig.item("done")))
        await _until(lambda: rig.tl.kinds().count("frame") >= 20)
        for _ in range(3):
            rig.press("3")
            await _settle(5)
        await report
        await rig.quiet()
        assert rig.says() == [f"{DONE} 汇报完毕。", RUNNING], "连按三下只念一次"
        assert len(rig.tasks.progress_calls) == 1
        await rig.stop()

    async def test_pressed_again_while_progress_is_being_read_is_dropped(self):
        rig = Rig()
        _running(rig)
        await rig.start()
        rig.press("3")
        await _until(lambda: rig.tl.kinds().count("frame") >= 10)
        rig.press("3")
        rig.press("3")
        await rig.quiet()
        assert rig.says() == [RUNNING]
        await rig.stop()

    async def test_pressed_during_a_decision_request_waits_for_it(self):
        """念「要你批准」时按 3：请求念完再报进度（按键当场收，但不插队）。"""
        rig = Rig()
        _waiting(rig)
        await rig.start()
        request = rig.item("needs_confirm", text=REQUEST)
        report = asyncio.create_task(rig.read_report(request))
        await _until(lambda: rig.tl.kinds().count("frame") >= 20)
        rig.press("3")
        await report
        await rig.quiet()
        script = render_announcement(request, confirm_help=APP_DECISION_HELP)
        assert rig.says()[0] == script
        assert rig.says()[1].startswith("在等你批准")
        assert "say_abort" not in rig.tl.kinds()
        await rig.stop()


class TestProgressGoesStale:
    async def test_task_finishes_mid_progress_retracts_it_and_the_report_follows(self):
        rig = Rig()
        _running(rig)
        await rig.start()
        rig.press("3")
        await _until(lambda: rig.tl.kinds().count("frame") >= 20)
        mark = rig.mark()
        # 任务做完：task 事件（done）先到——进度撤回、门关着等汇报
        rig.agent["status"] = "idle"
        await rig.event(id="t1", status="done", announcement=DONE, announced=False)
        await _until(lambda: "say_abort" in rig.tl.kinds())
        await rig.read_report(rig.item("done"))  # 分发器被叫醒，接着念汇报
        await rig.quiet()
        after = rig.tl.items[mark:]
        kinds = [entry[0] for entry in after]
        assert kinds.index("say_abort") < kinds.index("say_end"), "作废帧在这句 say_end 之前"
        assert rig.says_since(mark) == [f"{DONE} 汇报完毕。"]
        assert rig.frames_between(RUNNING) < 200, "进度没念完就停了"
        report_at = after.index(("say_start", f"{DONE} 汇报完毕。"))
        between = [entry[1] for entry in after[:report_at] if entry[0] == "phase"]
        assert "listening" not in between, "撤回进度到念汇报之间不闪「在听」"
        assert rig.phases_since(mark)[-1] == "listening", "汇报念完、真空闲了才开门"
        await rig.stop()

    async def test_decided_mid_progress_confirms_right_after(self):
        """念「在等你批准」的进度途中按了 1：进度停，紧跟确认句。"""
        rig = Rig()
        _waiting(rig)
        rig.tasks.pending = PendingDecision(kind="confirm", task_id="t1", prompt=REQUEST, options=(), count=1)
        await rig.start()
        rig.press("3")
        await _until(lambda: rig.tl.kinds().count("frame") >= 20)
        rig.agent["status"] = "running"
        rig.press("1")
        await rig.quiet()
        assert rig.tasks.approved == ["t1"]
        says = rig.says()
        assert says[0].startswith("在等你批准")
        assert says[1:] == [DECISION_CONFIRM_ALLOW], "确认句只念一次，紧跟在被撤回的进度后面"
        assert "say_abort" in rig.tl.kinds()
        assert rig.tl.phases()[-1] == "working"
        await rig.stop()

    async def test_the_same_progress_twice_is_replayed_without_tts(self):
        rig = Rig()
        _running(rig)
        await rig.start()
        rig.press("3")
        await rig.quiet()
        synthesized = list(rig.tts.spoken)
        rig.press("3")
        await rig.quiet()
        assert rig.says() == [RUNNING, RUNNING]
        assert rig.tts.spoken == synthesized, "一字没变：直接回放，不再合成"
        assert rig.frames_between(RUNNING) > 0
        # 进度变了（多干了一分钟）：重新合成
        rig.tasks.progress["s1"] = SessionProgress(
            spoken=RUNNING.replace("3 分钟", "4 分钟"), state="running", task_id="t1", status="running"
        )
        rig.press("3")
        await rig.quiet()
        assert len(rig.tts.spoken) == len(synthesized) + 1
        await rig.stop()


class TestProgressAroundTheCall:
    async def test_pressed_while_connecting_comes_after_the_greeting(self):
        rig = Rig(greeting="在呢，你说。", uplink_frames=5)
        _running(rig)
        await rig.start(greet=True)
        assert rig.tl.phases()[0] == "connecting"
        rig.press("3")
        await rig.quiet()
        assert rig.says() == ["在呢，你说。", RUNNING], "排在问候语后面"
        assert rig.tl.phases()[-1] == "connecting", "麦克风还没送来真声音：仍是接通中"
        await rig.stop()

    async def test_hung_up_before_it_was_read_says_nothing(self):
        rig = Rig()
        _running(rig, task_id="t2")
        await rig.start()
        report = asyncio.create_task(rig.read_report(rig.item("done")))
        await _until(lambda: rig.tl.kinds().count("frame") >= 20)
        rig.press("3")
        await _settle(10)
        rig.conn.push(CallEnd())
        with __import__("contextlib").suppress(Exception):
            await report
        await rig.quiet()
        assert RUNNING not in rig.says(), "排着的进度属于挂断的那通电话，不念"
        assert rig.tasks.progress_calls == [], "也不去查"
        await rig.stop()

    async def test_a_slow_key_reply_after_hanging_up_is_not_read(self):
        """按 1 在通话里按的，回话挂断之后才回来：不念（以前落进 App 的普通播放）。"""
        rig = Rig()
        _waiting(rig)
        rig.tasks.pending = PendingDecision(kind="confirm", task_id="t1", prompt=REQUEST, options=(), count=1)
        gate = asyncio.Event()
        real = rig.tasks.approve

        async def slow(task_id):
            await gate.wait()
            return await real(task_id)

        rig.tasks.approve = slow
        await rig.start()
        rig.press("1")
        await _settle(20)
        rig.conn.push(CallEnd())
        await _settle(20)
        gate.set()
        await rig.quiet()
        assert rig.tasks.approved == ["t1"], "批准照样做了"
        assert rig.says() == [], "回话属于挂断的那通电话，不念"
        await rig.stop()

    async def test_after_hanging_up_keys_work_in_app_mode(self):
        rig = Rig()
        _running(rig)
        await rig.start()
        rig.conn.push(CallEnd())
        await _settle(20)
        rig.press("3")
        await rig.quiet()
        assert rig.says() == [RUNNING], "挂断之后是按住说话模式：照常在 App 里念"
        await rig.stop()


# ── 0 重听 ───────────────────────────────────────────────────────────────


class TestRepeat:
    async def test_nothing_yet(self):
        rig = await Rig().start()
        rig.press("0")
        await rig.quiet()
        assert rig.says() == [NOTHING_TO_REPEAT]
        assert is_fixed(NOTHING_TO_REPEAT)
        assert rig.tl.phases()[-1] == "listening"
        await rig.stop()

    async def test_the_last_report_is_replayed_without_tts(self):
        rig = await Rig().start()
        await rig.read_report(rig.item("done"))
        await rig.quiet()
        synthesized = list(rig.tts.spoken)
        mark = rig.mark()
        rig.press("0")
        await rig.quiet()
        script = f"{DONE} 汇报完毕。"
        assert rig.says_since(mark) == [script]
        assert rig.tts.spoken == synthesized, "重听直接回放，不调 TTS"
        assert rig.frames_between(script) > 0
        assert rig.phases_since(mark)[-1] == "listening"
        await rig.stop()

    async def test_confirmations_and_replies_are_not_what_is_repeated(self):
        """汇报之后又念了一句「收到，我这就去办」：按 0 重听的还是那条汇报。"""
        rig = await Rig().start()
        await rig.read_report(rig.item("done"))
        await rig.session.say("收到，我这就去办，完成之后回拨给你。")
        await rig.quiet()
        rig.press("0")
        await rig.quiet()
        assert rig.says()[-1] == f"{DONE} 汇报完毕。"
        await rig.stop()

    async def test_zero_during_a_report_restarts_it_from_the_top(self):
        rig = await Rig().start()
        script = f"{DONE} 汇报完毕。"
        report = asyncio.create_task(rig.read_report(rig.item("done")))
        await _until(lambda: rig.tl.kinds().count("frame") >= 40)
        rig.press("0")
        await report
        await rig.quiet()
        assert rig.says() == [script, script], "从头再来一遍，不是念完再重听"
        assert ("say_abort", "重听，从头念") in rig.tl.items
        assert rig.tts.spoken.count(script) == 1, "从头重念也不再合成"
        assert rig.tasks.marked == ["t1"], "只销一次账"
        # 重来的那一遍念完整了：留着音频，之后再按 0 直接回放
        assert rig.book.last("s1").audio is not None
        await rig.stop()

    async def test_zero_pressed_three_times_restarts_once(self):
        rig = await Rig().start()
        report = asyncio.create_task(rig.read_report(rig.item("done")))
        await _until(lambda: rig.tl.kinds().count("frame") >= 40)
        for _ in range(3):
            rig.press("0")
            await _settle(3)
        await report
        await rig.quiet()
        assert len(rig.says()) == 2, "连按三下只重来一次"
        await rig.stop()

    async def test_zero_during_a_decision_request_restarts_it(self):
        rig = Rig()
        _waiting(rig)
        await rig.start()
        request = rig.item("needs_confirm", text=REQUEST)
        report = asyncio.create_task(rig.read_report(request))
        await _until(lambda: rig.tl.kinds().count("frame") >= 40)
        rig.press("0")
        await report
        await rig.quiet()
        script = render_announcement(request, confirm_help=APP_DECISION_HELP)
        assert rig.says() == [script, script]
        await rig.stop()

    async def test_a_request_that_was_decided_is_not_read_again(self):
        """重听一条已经批准了的请求：念「那条请求已经批准了。」，不原样重念。"""
        rig = Rig()
        _waiting(rig)
        await rig.start()
        request = rig.item("needs_confirm", text=REQUEST)
        await rig.read_report(request)
        await rig.quiet()
        # 别的设备上批了：事件流带着 decision
        rig.tasks.tasks["t1"] = rig.item("running", text=REQUEST)
        await rig.event(id="t1", status="running", decision="allow")
        mark = rig.mark()
        rig.press("0")
        await rig.quiet()
        assert rig.says_since(mark) == [REPEAT_ALLOWED]
        assert is_fixed(REPEAT_ALLOWED)
        await rig.stop()

    async def test_a_request_decided_without_a_known_decision(self):
        rig = Rig()
        _waiting(rig)
        await rig.start()
        await rig.read_report(rig.item("needs_confirm", text=REQUEST))
        await rig.quiet()
        rig.tasks.tasks["t1"] = rig.item("done", text="做完了。")
        mark = rig.mark()
        rig.press("0")
        await rig.quiet()
        assert rig.says_since(mark) == [REPEAT_HANDLED]
        await rig.stop()

    async def test_a_request_still_waiting_is_replayed_and_can_be_decided_mid_way(self):
        rig = Rig()
        _waiting(rig)
        rig.tasks.pending = PendingDecision(kind="confirm", task_id="t1", prompt=REQUEST, options=(), count=1)
        await rig.start()
        request = rig.item("needs_confirm", text=REQUEST)
        await rig.read_report(request)
        await rig.quiet()
        synthesized = list(rig.tts.spoken)
        first = rig.tl.kinds().count("frame")
        rig.press("0")
        await _until(lambda: rig.tl.kinds().count("frame") >= first + 20)
        rig.agent["status"] = "running"
        rig.press("1")
        await rig.quiet()
        script = render_announcement(request, confirm_help=APP_DECISION_HELP)
        assert rig.says() == [script, script, DECISION_CONFIRM_ALLOW]
        assert rig.tts.spoken[: len(synthesized)] == synthesized
        assert script not in rig.tts.spoken[len(synthesized):], "重听回放，不合成"
        assert rig.tl.kinds().count("say_abort") == 1, "重听念到一半批了：当场停"
        assert rig.tasks.approved == ["t1"]
        await rig.stop()

    async def test_after_progress_zero_looks_progress_up_again(self):
        rig = Rig()
        _running(rig)
        await rig.start()
        rig.press("3")
        await rig.quiet()
        synthesized = list(rig.tts.spoken)
        rig.press("0")
        await rig.quiet()
        assert rig.says() == [RUNNING, RUNNING]
        assert len(rig.tasks.progress_calls) == 2, "重听进度 = 现查一次"
        assert rig.tts.spoken == synthesized, "一字没变：回放"
        # 任务做完了再按 0：现查出来的是新状态，不回放过时的进度
        rig.tasks.progress["s1"] = SessionProgress(spoken=IDLE, state="idle")
        rig.press("0")
        await rig.quiet()
        assert rig.says()[-1] == IDLE
        await rig.stop()

    async def test_only_the_bound_session_is_repeated(self):
        rig = await Rig().start()
        item = rig.item("done")
        other = PendingAnnouncement(
            task_id="t9", status="done", announcement="B 会话的汇报。", instruction="B",
            agent_session_id="s2",
        )
        await rig.read_report(item)
        await rig.quiet()
        rig.tasks.tasks["t9"] = other
        await rig.client.play_report(other)  # 这一条把连接绑到了 s2
        await rig.quiet()
        rig.client.agent_session_id = "s1"  # 用户回到 s1 的会话页
        rig.press("0")
        await rig.quiet()
        assert rig.says()[-1] == f"{DONE} 汇报完毕。"
        await rig.stop()

    async def test_without_memory_a_waiting_request_is_rebuilt(self):
        """网关重启过（没留着上一条）、会话里挂着请求：现拼那条请求念。"""
        rig = Rig()
        _waiting(rig)
        request = rig.item("needs_confirm", text=REQUEST)
        rig.tasks.tasks["t1"] = request
        await rig.start()
        rig.press("0")
        await rig.quiet()
        assert rig.says() == [render_announcement(request, confirm_help=APP_DECISION_HELP)]
        await rig.stop()

    async def test_a_report_cut_by_hanging_up_is_synthesized_again(self):
        rig = await Rig().start()
        report = asyncio.create_task(rig.read_report(rig.item("done")))
        await _until(lambda: rig.tl.kinds().count("frame") >= 20)
        rig.conn.push(CallEnd())
        with __import__("contextlib").suppress(Exception):
            await report
        await rig.quiet()
        assert rig.book.last("s1").audio is None, "没念完整：不留半句音频"
        before = len(rig.tts.spoken)
        rig.press("0")
        await rig.quiet()
        assert rig.says()[-1] == f"{DONE} 汇报完毕。"
        assert len(rig.tts.spoken) == before + 1, "没留音频的只好重新合成"
        await rig.stop()

    async def test_zero_during_a_plain_reply_queues_the_repeat_after_it(self):
        """念的是确认句 / 回话这类（不能从头重念）：重听排在它后面。"""
        rig = await Rig().start()
        await rig.read_report(rig.item("done"))
        await rig.quiet()
        mark = rig.mark()
        say = asyncio.create_task(rig.session.say("好，" + "这是一句很长的回话" * 3))
        await _until(lambda: "say_start" in [e[0] for e in rig.tl.items[mark:]])
        rig.press("0")
        await say
        await rig.quiet()
        assert rig.says_since(mark)[-1] == f"{DONE} 汇报完毕。"
        assert "say_abort" not in [e[0] for e in rig.tl.items[mark:]]
        await rig.stop()


class TestSamePathForScreenAndDialKeys:
    async def test_a_hotkey_frame_is_a_digit_event(self):
        """屏幕上的「进度」/「重听」和通话里的拨号键 3 / 0：都是同一帧 hotkey。"""
        fake = FakeServerConn(['{"type": "hotkey", "key": "3"}', '{"type": "hotkey", "key": "0"}'])
        transport = WsTransport(WsConnection(fake))
        events = [event async for event in transport.events()]
        assert events == [DtmfIn("3"), DtmfIn("0")]

    async def test_the_handler_returns_lazy_speech_for_3_and_0(self):
        rig = Rig()
        handler = app_dtmf_handler(rig.router, lambda: rig.session, rig.client, rig.feedback, rig.desk)
        assert isinstance(await handler("3"), LazySpeech)
        assert isinstance(await handler("0"), LazySpeech)


class TestRepeatAfterMyOwnKey:
    async def test_pressing_1_then_0_says_it_was_approved(self):
        """自己按 1 批的（老 task-server 不推 decision 事件也一样）：重听念「已经批准了」。"""
        rig = Rig()
        _waiting(rig)
        rig.tasks.pending = PendingDecision(kind="confirm", task_id="t1", prompt=REQUEST, options=(), count=1)
        await rig.start()
        await rig.read_report(rig.item("needs_confirm", text=REQUEST))
        await rig.quiet()
        rig.agent["status"] = "running"
        rig.press("1")
        await rig.quiet()
        rig.tasks.tasks["t1"] = rig.item("running", text=REQUEST)
        rig.press("0")
        await rig.quiet()
        assert rig.says()[-2:] == [DECISION_CONFIRM_ALLOW, REPEAT_ALLOWED]
        await rig.stop()

    async def test_decided_on_screen_before_the_request_was_even_read(self):
        """请求还没轮到念就在屏幕上批了（端到端 C 段先撞到的）：决定比「记下那条请求」早，
        重听照样念「已经批准了」，不是笼统的「已经处理了」。"""
        rig = Rig()
        _waiting(rig)
        await rig.start()
        await rig.feedback.on_decision("t1", None, "allow", True)
        rig.tasks.tasks["t1"] = rig.item("running", text=REQUEST)
        await rig.client.play_report(rig.item("needs_confirm", text=REQUEST))
        await rig.quiet()
        mark = rig.mark()
        rig.press("0")
        await rig.quiet()
        assert rig.says_since(mark) == [REPEAT_ALLOWED]
        await rig.stop()
