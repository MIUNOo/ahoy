# SPDX-License-Identifier: AGPL-3.0-only
"""汇报期间的保护：不被指令打断，而且指令不会因此丢掉。

用户反馈"汇报中途就结束，听不到完整的内容"。真因是 TTS 断线后静默截断
（见 test_tts_reconnect.py），但用户同时提了一条明确要求：汇报的时候不接收
他这边的指令。

这里要同时守住两件相反的事：

- 汇报播到一半不能被任何指令抢走音频通道
- 用户在汇报期间按的键**不能丢**。丢了就回到之前那个坑："按 1 批准了，
  他却说没有要批准的任务" —— 用户会认为热键又坏了。

所以是「押后」而不是「丢弃」：汇报期间收到的按键存起来，念完再处理。
"""

from __future__ import annotations

import asyncio

import pytest

from voice_gateway.asr import Transcript
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.registry import CallContext
from voice_gateway.session import CallSession
from voice_gateway.transport import TransportEvent


class FakeTransport:
    def __init__(self, incoming: list[TransportEvent] | None = None) -> None:
        self._incoming = incoming or []
        self.sent: list[bytes] = []

    async def events(self):
        for event in self._incoming:
            yield event
            await asyncio.sleep(0)

    async def send_frame(self, pcm_frame: bytes) -> None:
        self.sent.append(pcm_frame)

    async def hangup(self) -> None:
        pass


class FakeAsr:
    def __init__(self, transcripts: list[Transcript] | None = None) -> None:
        self._transcripts = transcripts or []
        self.finished = False

    async def feed(self, pcm: bytes) -> None:
        pass

    async def finish(self) -> None:
        self.finished = True

    async def results(self):
        for transcript in self._transcripts:
            yield transcript
            await asyncio.sleep(0)


class SlowTts:
    """按字数产出音频，慢到足以让"汇报进行中"这个窗口真实存在。"""

    def __init__(self, frames: int = 6) -> None:
        self.spoken: list[str] = []
        self._frames = frames

    async def synthesize(self, text: str):
        self.spoken.append(text)
        for _ in range(self._frames):
            yield b"\x33" * BYTES_PER_FRAME
            await asyncio.sleep(0)


class FakeVad:
    def feed(self, pcm: bytes):
        return []


def _session(*, tts=None, asr=None, conn=None, **kw):
    session = CallSession(
        conn or FakeTransport(),
        CallContext(
            call_uuid="u-1",
            channel_id="c-1",
            caller_number="1000",
            direction="outbound",
        ),
        asr=asr or FakeAsr(),
        tts=tts or SlowTts(),
        vad=FakeVad(),
        **kw,
    )
    session.player._frame_ms = 1
    return session


class TestReportIsNotInterrupted:
    async def test_digit_pressed_during_a_report_is_handled_after_it(self):
        """按键不在「当场处理」的例外名单（:data:`IMMEDIATE_DIGITS`）里：押后，
        等汇报念完再处理。1/2/5 是例外，见下面
        ``test_1_and_2_pressed_during_a_report_are_handled_at_once``。"""
        handled: list[tuple[str, bool]] = []
        tts = SlowTts(frames=8)
        session_box: list = []

        async def dtmf_handler(digit: str) -> str:
            handled.append((digit, session_box[0]._report_in_progress))
            return None

        session = _session(
            tts=tts,
            greeting="项目现状如下。",
            greeting_is_report=True,
            dtmf_handler=dtmf_handler,
        )
        session_box.append(session)

        async def press_midway():
            await asyncio.sleep(0)
            await session.on_dtmf("4")

        await asyncio.gather(session.run(), press_midway())

        assert handled == [("4", False)], "按键不能丢，而且得等汇报念完才处理（这时已经念完了）"

    async def test_1_and_2_pressed_during_a_report_are_handled_at_once(self):
        """1（批准）/ 2（否决）和 5 一样当场处理（2026-10-12 D1）：这是用户刚做的
        决定，agent 在后台等这个键往下走，不该被一段跟这个决定无关的汇报拖住——
        真等汇报念完才处理，等于逼用户把整句听完才算数。"""
        handled: list[tuple[str, bool]] = []
        tts = SlowTts(frames=8)
        session_box: list = []

        async def dtmf_handler(digit: str) -> str | None:
            # 记下按下这一刻汇报是不是还在念——这才是「当场」与「押后」的真实区别，
            # 不是 len(tts.spoken)：这条汇报只合成一次，整段播放期间这个数字都不变。
            handled.append((digit, session_box[0]._report_in_progress))
            return None

        session = _session(
            tts=tts,
            greeting="项目现状如下。",
            greeting_is_report=True,
            dtmf_handler=dtmf_handler,
        )
        session_box.append(session)

        async def press_midway():
            await asyncio.sleep(0)
            await session.on_dtmf("1")
            await session.on_dtmf("2")

        await asyncio.gather(session.run(), press_midway())

        assert handled == [("1", True), ("2", True)], "汇报还没念完就当场处理了，没押后"

    async def test_report_audio_is_delivered_in_full(self):
        """汇报期间来了按键，音频量也不能少一帧。"""
        tts = SlowTts(frames=8)
        conn = FakeTransport()

        async def dtmf_handler(digit: str) -> str:
            return None

        session = _session(
            tts=tts,
            conn=conn,
            greeting="很长的汇报。",
            greeting_is_report=True,
            dtmf_handler=dtmf_handler,
        )

        async def press_midway():
            await asyncio.sleep(0)
            await session.on_dtmf("1")

        await asyncio.gather(session.run(), press_midway())

        assert len(conn.sent) == 8, "汇报的每一帧都要送出去"

    async def test_speech_during_a_report_does_not_trigger_a_reply(self):
        """汇报期间说的话不当指令 —— 多半也就是听筒里的回声。"""
        asked: list[str] = []

        async def responder(text: str) -> str:
            asked.append(text)
            return "好的"

        asr = FakeAsr([Transcript(text="喂", definite=True)])
        session = _session(
            asr=asr,
            greeting="汇报内容。",
            greeting_is_report=True,
            responder=responder,
        )
        await session.run()

        assert asked == [], "汇报期间不该把用户的话当指令"


class TestCompletionNotice:
    """每段汇报都要有明确的结束语。

    电话里没有进度条，用户分不清"念完了"和"断了" —— 这次的反馈正是从
    "有的时候在汇报中途就结束"开始的，而其中一部分其实是正常念完的短汇报。
    """

    def test_a_report_is_signed_off(self):
        from voice_gateway.__main__ import REPORT_DONE, finish_report

        assert finish_report("改了三个文件。").endswith(REPORT_DONE)

    def test_the_original_text_is_kept(self):
        from voice_gateway.__main__ import finish_report

        assert finish_report("改了三个文件。").startswith("改了三个文件。")

    def test_an_empty_report_is_still_signed_off(self):
        from voice_gateway.__main__ import REPORT_DONE, finish_report

        assert finish_report("") == REPORT_DONE
        assert finish_report("   ") == REPORT_DONE

    def test_it_is_not_appended_twice(self):
        """补报会把多条汇报串起来念，别让结束语叠罗汉。"""
        from voice_gateway.__main__ import finish_report

        once = finish_report("改了三个文件。")
        assert finish_report(once) == once


class TestOrdinaryCallsAreUnaffected:
    async def test_a_plain_greeting_still_accepts_commands(self):
        """普通呼入的问候语不设防，否则会把用户抢答的指令吞掉。"""
        asked: list[str] = []

        async def responder(text: str) -> str:
            asked.append(text)
            return None

        asr = FakeAsr([Transcript(text="干活", definite=True)])
        session = _session(asr=asr, greeting="你好，我在。", responder=responder)
        await session.run()

        assert asked == ["干活"]


class TestDecisionAnnouncement:
    """决策播报要把每个数字的含义逐个念出来。

    按键含义随挂着的决策类型变（有多选问题挂着时 1234 临时变成选项），
    用户记不住这张动态表，也不该记 —— 所以不能用固定的 HOTKEY_HELP 串，
    要按当前决策现拼。
    """

    def test_each_option_is_read_with_its_digit(self):
        from voice_gateway.__main__ import decision_announcement
        from voice_gateway.taskclient import PendingDecision

        text = decision_announcement(
            PendingDecision("choice", "t1", "用哪种？", ("直接改", "新增函数"), 1)
        )
        assert "按 1" in text and "直接改" in text
        assert "按 2" in text and "新增函数" in text

    def test_a_plan_offers_the_full_reading(self):
        from voice_gateway.__main__ import decision_announcement
        from voice_gateway.taskclient import PendingDecision

        text = decision_announcement(PendingDecision("plan", "t1", "要改三个文件。", (), 1))
        assert "按 1" in text
        assert "按 7" in text

    def test_every_decision_is_signed_off(self):
        """汇报都要有结束语，决策播报也是汇报。"""
        from voice_gateway.__main__ import REPORT_DONE, decision_announcement
        from voice_gateway.taskclient import PendingDecision

        text = decision_announcement(PendingDecision("plan", "t1", "摘要", (), 1))
        assert text.endswith(REPORT_DONE)

    def test_a_bare_confirmation_still_gets_the_full_hotkey_table(self):
        """confirm 没有专属的按键（1/2 就是原来的批准/否决），照旧用通用串念全。"""
        from voice_gateway.__main__ import decision_announcement
        from voice_gateway.taskclient import PendingDecision

        text = decision_announcement(PendingDecision("confirm", "t1", "要我继续吗？", (), 1))
        # confirm 没有 choice/plan 那种临时改写的按键，1/2 就是通用意义上的
        # 批准/否决 —— 沿用既有的 HOTKEY_HELP 通用串即可，不需要专属措辞。
        assert "按 1" in text and "批准" in text
        assert "否决" in text
        assert text.endswith("汇报完毕。")

    def test_a_choice_without_options_gets_an_explicit_fallback_not_a_dead_end(self):
        """options 拿不到时不能摆出"选一个"的架势却一个选项都报不出来。

        这不是假设性的场景——`_opening()` 在这次播报不是服务端 `/pending-decision`
        报的"队首"任务时，就会拿着一个 `options=()` 的 PendingDecision 调用
        这里。原来的实现会拼出"{prompt}  ，按 0 重听。"：没有选项、引导按 0
        重听，而重听只会听到同一句残缺的话，用户在这一步彻底卡住。
        """
        from voice_gateway.__main__ import decision_announcement
        from voice_gateway.taskclient import PendingDecision

        text = decision_announcement(PendingDecision("choice", "t1", "用哪种？", (), 1))

        assert "用哪种？" in text
        # 明确说清楚发生了什么，而不是留一句空壳的"按 0 重听"
        assert "按 0 重听" not in text
        assert "稍后再打给我" in text
        assert text.endswith("汇报完毕。")


class TestOpeningAnnouncesPendingDecisions:
    """回拨接通后，`_opening()` 要把待决策念成能听懂的播报稿，而不是干巴巴的摘要。

    三种停顿（confirm/plan/choice）共用同一条路径 —— 播报结构一样，只是
    措辞不同，所以这里对三种 kind 各测一遍，确认没有另开一条平行分支漏掉
    某一种。
    """

    def _gateway(self, *, task, decision=None):
        from voice_gateway.__main__ import Gateway

        gateway = Gateway.__new__(Gateway)
        gateway.tasks = _FakeTasksForOpening(task=task, decision=decision)
        return gateway

    async def test_choice_reads_each_option_and_arms_the_router(self):
        from voice_gateway.dialog import DialogRouter
        from voice_gateway.registry import CallContext
        from voice_gateway.taskclient import PendingAnnouncement, PendingDecision

        task = PendingAnnouncement(
            task_id="t-choice", status="needs_choice", announcement="用哪种？", instruction="改一下"
        )
        decision = PendingDecision(
            "choice", "t-choice", "用哪种？", ("直接改", "新增函数"), 1
        )
        gateway = self._gateway(task=task, decision=decision)
        router = DialogRouter(gateway.tasks, "1000")
        context = CallContext(
            call_uuid="u1", channel_id="c1", caller_number="1000",
            direction="outbound", task_id="t-choice",
        )

        greeting, _after, is_report = await gateway._opening(context, router)

        assert "按 1" in greeting and "直接改" in greeting
        assert "按 2" in greeting and "新增函数" in greeting
        assert greeting.endswith("汇报完毕。")
        assert is_report is True
        # router 要对准这条正在播报的决策，接通后按键才能按选项处理，
        # 不能停在 arm() 从服务端拉到的那个默认状态。
        assert router.pending == decision

    async def test_plan_reads_the_full_hotkey_meaning(self):
        from voice_gateway.dialog import DialogRouter
        from voice_gateway.registry import CallContext
        from voice_gateway.taskclient import PendingAnnouncement, PendingDecision

        task = PendingAnnouncement(
            task_id="t-plan", status="needs_plan", announcement="要改三个文件。", instruction="重构一下"
        )
        decision = PendingDecision("plan", "t-plan", "要改三个文件。", (), 1)
        gateway = self._gateway(task=task, decision=decision)
        router = DialogRouter(gateway.tasks, "1000")
        context = CallContext(
            call_uuid="u2", channel_id="c2", caller_number="1000",
            direction="outbound", task_id="t-plan",
        )

        greeting, _after, is_report = await gateway._opening(context, router)

        assert "按 1" in greeting
        assert "按 7" in greeting
        assert greeting.endswith("汇报完毕。")
        assert is_report is True

    async def test_confirm_still_works_after_the_shared_refactor(self):
        """needs_confirm 本来就有专属分支，重构成三选一共用之后不能退化。"""
        from voice_gateway.dialog import DialogRouter
        from voice_gateway.registry import CallContext
        from voice_gateway.taskclient import PendingAnnouncement, PendingDecision

        task = PendingAnnouncement(
            task_id="t-confirm", status="needs_confirm", announcement="要我继续吗？", instruction="干活"
        )
        decision = PendingDecision("confirm", "t-confirm", "要我继续吗？", (), 1)
        gateway = self._gateway(task=task, decision=decision)
        router = DialogRouter(gateway.tasks, "1000")
        context = CallContext(
            call_uuid="u3", channel_id="c3", caller_number="1000",
            direction="outbound", task_id="t-confirm",
        )

        greeting, _after, is_report = await gateway._opening(context, router)

        assert "要我继续吗？" in greeting
        assert "按 1" in greeting and "批准" in greeting
        assert greeting.endswith("汇报完毕。")
        assert is_report is True
        assert router.pending_task_id == "t-confirm"

    async def test_choice_falls_back_when_this_task_is_not_the_one_arm_reported(self):
        """这次播报的任务和 arm() 拉到的"队首"决策不是同一个任务时的退化路径。

        task-server 的执行器串行跑任务、遇到停顿就转去跑下一个排队任务，
        所以可能同时有不止一个任务处在等待态；而 `/pending-decision`
        只报最早的那个。这里让 `decision.task_id` 和 `task.task_id` 不同，
        模拟"正在播报的不是队首"——不需要真的构造并发或时序。
        """
        from voice_gateway.dialog import DialogRouter
        from voice_gateway.registry import CallContext
        from voice_gateway.taskclient import PendingAnnouncement, PendingDecision

        task = PendingAnnouncement(
            task_id="t-choice-2", status="needs_choice", announcement="用哪种？", instruction="改一下"
        )
        # 队首挂着的是另一个任务（t-choice-1），跟这次播报的 t-choice-2 对不上。
        decision = PendingDecision(
            "choice", "t-choice-1", "别的问题", ("A", "B"), 2
        )
        gateway = self._gateway(task=task, decision=decision)
        router = DialogRouter(gateway.tasks, "1000")
        context = CallContext(
            call_uuid="u4", channel_id="c4", caller_number="1000",
            direction="outbound", task_id="t-choice-2",
        )

        greeting, _after, is_report = await gateway._opening(context, router)

        assert "用哪种？" in greeting
        assert "按 0 重听" not in greeting, "重听只会听到同一句残缺的话，不能引导过去"
        assert "稍后再打给我" in greeting
        assert greeting.endswith("汇报完毕。")
        assert is_report is True
        # router 要对准这次实际播报的任务，不能停在队首那个不相关的决策上
        assert router.pending.task_id == "t-choice-2"


class TestOneCallbackCarriesTheWholeQueue:
    """一通回拨要把队列里已完工的结果一起念掉，而不是一个任务打一次电话。

    电话里说的每一句都是一个任务，执行器串行跑完，于是"说了三件事"变成
    "被打三次电话"——用户的原话是"刚刚为什么给我打了"。响一次和响三次
    能传达的信息是一样的，区别只是骚扰。
    """

    def _gateway(self, *, task, decision=None, queue=(), raises=False):
        from voice_gateway.__main__ import Gateway

        gateway = Gateway.__new__(Gateway)
        gateway.tasks = _FakeTasksForOpening(
            task=task, decision=decision, queue=queue, raises=raises
        )
        return gateway

    def _context(self, task_id):
        from voice_gateway.registry import CallContext

        return CallContext(
            call_uuid="u", channel_id="c", caller_number="1000",
            direction="outbound", task_id=task_id,
        )

    def _done(self, task_id, announcement):
        from voice_gateway.taskclient import PendingAnnouncement

        return PendingAnnouncement(
            task_id=task_id, status="done", announcement=announcement,
            instruction="干活",
        )

    async def _open(self, gateway, task_id):
        from voice_gateway.dialog import DialogRouter

        router = DialogRouter(gateway.tasks, "1000")
        return await gateway._opening(self._context(task_id), router)

    async def test_other_finished_results_are_read_in_the_same_call(self):
        gateway = self._gateway(
            task=self._done("t-1", "第一件做完了。"),
            queue=[self._done("t-2", "第二件做完了。")],
        )

        greeting, after, is_report = await self._open(gateway, "t-1")

        assert "第一件做完了。" in greeting
        assert "第二件做完了。" in greeting
        assert is_report is True
        assert greeting.count("汇报完毕。") == 1, "结束语只该在最后出现一次"

        # 念完才一起销账 —— 顺带念的那条不能留在队列里，否则还是要再打一次
        await after()
        assert gateway.tasks.marked == ["t-1", "t-2"]

    async def test_nothing_else_queued_reads_exactly_like_before(self):
        gateway = self._gateway(task=self._done("t-1", "做完了。"))

        greeting, after, _is_report = await self._open(gateway, "t-1")

        assert greeting == "做完了。 汇报完毕。"
        await after()
        assert gateway.tasks.marked == ["t-1"]

    async def test_a_pending_decision_is_read_last_so_the_keys_stay_fresh(self):
        from voice_gateway.taskclient import PendingAnnouncement, PendingDecision

        task = PendingAnnouncement(
            task_id="t-choice", status="needs_choice", announcement="用哪种？",
            instruction="改一下",
        )
        decision = PendingDecision("choice", "t-choice", "用哪种？", ("直接改", "新增函数"), 1)
        gateway = self._gateway(
            task=task, decision=decision, queue=[self._done("t-2", "别的做完了。")]
        )

        greeting, after, _is_report = await self._open(gateway, "t-choice")

        assert greeting.index("别的做完了。") < greeting.index("用哪种？"), (
            "按键表是听完立刻要用的，后面再接一段完工汇报，用户已经忘了该按几"
        )
        assert "按 1 选直接改" in greeting
        await after()
        assert gateway.tasks.marked == ["t-choice", "t-2"]

    async def test_other_waiting_tasks_are_not_folded_in(self):
        """等待类不折叠：按键表同时只能对准一个决策。"""
        from voice_gateway.taskclient import PendingAnnouncement

        waiting = PendingAnnouncement(
            task_id="t-2", status="needs_confirm", announcement="要我继续吗？",
            instruction="干活",
        )
        gateway = self._gateway(task=self._done("t-1", "做完了。"), queue=[waiting])

        greeting, after, _is_report = await self._open(gateway, "t-1")

        assert "要我继续吗？" not in greeting
        await after()
        assert gateway.tasks.marked == ["t-1"], "没念的不能销账，否则这条就没人管了"

    async def test_a_long_queue_stops_at_the_cap_and_says_how_many_are_left(self):
        from voice_gateway.__main__ import MAX_FOLDED_ANNOUNCEMENTS

        queue = [self._done(f"t-{i}", f"第 {i} 件做完了。") for i in range(2, 6)]
        gateway = self._gateway(task=self._done("t-1", "第一件做完了。"), queue=queue)

        greeting, after, _is_report = await self._open(gateway, "t-1")

        left = len(queue) - MAX_FOLDED_ANNOUNCEMENTS
        assert f"还有 {left} 条结果" in greeting
        await after()
        assert len(gateway.tasks.marked) == 1 + MAX_FOLDED_ANNOUNCEMENTS

    async def test_one_failed_write_off_does_not_strand_the_others(self):
        """销账是一条一次 HTTP 调用，中间那条失败不该连累后面的。

        排在后面的那条明明已经念给用户听了，却因为别人的错误留在队列里，
        下一通电话会把它原样再念一遍 —— 折叠播报反而制造了重复播报。
        """
        gateway = self._gateway(
            task=self._done("t-1", "第一件做完了。"),
            queue=[self._done("t-2", "第二件做完了。"), self._done("t-3", "第三件做完了。")],
        )
        gateway.tasks.fail_marks = {"t-2"}

        _greeting, after, _is_report = await self._open(gateway, "t-1")

        await after()
        assert gateway.tasks.marked == ["t-1", "t-3"]

    async def test_a_broken_queue_still_delivers_this_one(self):
        """拉不到队列是"少念几条"，不能升级成"这通电话白打了"。"""
        gateway = self._gateway(task=self._done("t-1", "做完了。"), raises=True)

        greeting, after, _is_report = await self._open(gateway, "t-1")

        assert "做完了。" in greeting
        await after()
        assert gateway.tasks.marked == ["t-1"]


class _FakeAnnouncer:
    def __init__(self, undelivered=()) -> None:
        self._undelivered = list(undelivered)

    async def undelivered(self):
        return list(self._undelivered)


class _FakeTasksForInbound:
    """`_inbound_opening()` 只用得到 `auto_enabled`。"""

    def __init__(self, *, auto: bool = False) -> None:
        self._auto = auto

    async def auto_enabled(self):
        return self._auto


class TestInboundOpeningUsesTheLiveHotkeyTable:
    """呼入的开场白也要接上按键表 —— 此刻 `router.pending` 已由 `arm()` 填好。

    用固定的 HOTKEY_HELP 在 choice 挂着时是有害的：`hotkeys_for("choice")`
    已经把 1234 全改写成"选选项"，念"按 1 批准"等于让用户在一个选项都没
    听过的情况下按 1 定下一条不可逆的分支；想按 4 切 plan 模式的会得到
    "只有 2 个选项"。可达路径不止一条：主动打进来、回拨中途挂断后重拨、
    以及回拨三次未接后落进 undelivered() 的补报。
    """

    def _gateway(self, *, undelivered=(), auto=False):
        from voice_gateway.__main__ import Gateway

        gateway = Gateway.__new__(Gateway)
        gateway.tasks = _FakeTasksForInbound(auto=auto)
        gateway.announcer = _FakeAnnouncer(undelivered)
        return gateway

    def _router(self, decision=None):
        from voice_gateway.dialog import DialogRouter

        router = DialogRouter(object(), "1000")
        router.pending = decision
        return router

    async def test_a_pending_choice_is_read_out_option_by_option(self):
        from voice_gateway.taskclient import PendingDecision

        gateway = self._gateway()
        router = self._router(
            PendingDecision("choice", "t-1", "用哪种？", ("直接改", "新增函数"), 1)
        )

        greeting, _after, _is_report = await gateway._inbound_opening(router, 1)

        assert "按 1 选直接改" in greeting
        assert "按 2 选新增函数" in greeting
        assert "批准" not in greeting, "1 现在是选项，不是批准"

    async def test_a_pending_choice_asks_for_a_decision_not_a_confirmation(self):
        from voice_gateway.taskclient import PendingDecision

        gateway = self._gateway()
        router = self._router(PendingDecision("choice", "t-1", "用哪种？", ("甲", "乙"), 1))

        greeting, _after, _is_report = await gateway._inbound_opening(router, 1)
        assert "等你决定" in greeting

    async def test_a_pending_plan_offers_the_full_reading(self):
        from voice_gateway.taskclient import PendingDecision

        gateway = self._gateway()
        router = self._router(PendingDecision("plan", "t-1", "要改三个文件。", (), 1))

        greeting, _after, _is_report = await gateway._inbound_opening(router, 1)
        assert "按 7" in greeting

    async def test_a_pending_confirmation_keeps_the_old_wording(self):
        """confirm 本来就对，改动不能让它退化。"""
        from voice_gateway.taskclient import PendingDecision

        gateway = self._gateway()
        router = self._router(PendingDecision("confirm", "t-1", "要我继续吗？", (), 1))

        greeting, _after, _is_report = await gateway._inbound_opening(router, 1)
        assert "等你确认" in greeting
        assert "按 1 批准" in greeting

    async def test_nothing_waiting_still_greets_normally(self):
        from voice_gateway.__main__ import DEFAULT_GREETING

        gateway = self._gateway()
        greeting, after, is_report = await gateway._inbound_opening(self._router(), 0)
        assert greeting == DEFAULT_GREETING
        assert after is None
        assert is_report is False

    async def test_the_undelivered_backlog_reads_a_choice_properly(self):
        """回拨三次没接的 choice 会落进补报，那条也得逐个念出选项。"""
        from voice_gateway.taskclient import PendingAnnouncement, PendingDecision

        item = PendingAnnouncement(
            task_id="t-1", status="needs_choice", announcement="用哪种？",
            instruction="改一下", attempts=3,
        )
        gateway = self._gateway(undelivered=[item])
        router = self._router(
            PendingDecision("choice", "t-1", "用哪种？", ("直接改", "新增函数"), 1)
        )

        greeting, _after, is_report = await gateway._inbound_opening(router, 1)

        assert "按 1 选直接改" in greeting
        assert is_report is True
        assert greeting.endswith("汇报完毕。")

    async def test_a_backlog_item_that_is_not_the_armed_one_degrades_honestly(self):
        """补报的这条不是队首那个决策时，不能摆出"选一个"的架势却报不出选项。"""
        from voice_gateway.taskclient import PendingAnnouncement, PendingDecision

        item = PendingAnnouncement(
            task_id="t-2", status="needs_choice", announcement="用哪种？",
            instruction="改一下", attempts=3,
        )
        gateway = self._gateway(undelivered=[item])
        router = self._router(PendingDecision("choice", "t-1", "别的问题", ("A", "B"), 2))

        greeting, _after, _is_report = await gateway._inbound_opening(router, 0)
        assert "稍后再打给我" in greeting

    async def test_a_terminal_backlog_item_is_still_read_verbatim(self):
        """普通的完工/失败补报不该被决策播报的措辞污染。"""
        from voice_gateway.taskclient import PendingAnnouncement

        item = PendingAnnouncement(
            task_id="t-1", status="done", announcement="改好了三个文件。",
            instruction="改一下", attempts=3,
        )
        gateway = self._gateway(undelivered=[item])

        greeting, _after, _is_report = await gateway._inbound_opening(self._router(), 0)
        assert "改好了三个文件。" in greeting
        assert "按 1" not in greeting

    async def test_the_sign_off_is_not_scattered_through_the_greeting(self):
        """"汇报完毕"只该出现在最后一次 —— 中途冒出来用户会以为可以挂了。"""
        from voice_gateway.taskclient import PendingAnnouncement, PendingDecision

        item = PendingAnnouncement(
            task_id="t-1", status="needs_plan", announcement="要改三个文件。",
            instruction="改一下", attempts=3,
        )
        gateway = self._gateway(undelivered=[item], auto=True)
        router = self._router(PendingDecision("plan", "t-1", "要改三个文件。", (), 1))

        greeting, _after, _is_report = await gateway._inbound_opening(router, 1)
        assert greeting.count("汇报完毕。") == 1
        assert greeting.endswith("汇报完毕。")


class _FakeTasksForOpening:
    """`_opening()` 用得到 `get_task`、`pending_decision`、`pending_announcements`。

    ``queue`` 是待播报队列里**除这次播报之外**的其它任务；``raises`` 用来模拟
    task-server 连不上，验证拿不到队列时至少还能把这一条念出去。``fail_marks``
    里的 task_id 销账时会报错，用来模拟只有其中一条写不进去。
    """

    def __init__(self, *, task, decision=None, queue=(), raises=False) -> None:
        self._task = task
        self._decision = decision
        self._queue = list(queue)
        self._raises = raises
        self.fail_marks: set[str] = set()
        self.marked: list[str] = []

    async def get_task(self, task_id):
        assert task_id == self._task.task_id
        return self._task

    async def pending_decision(self):
        return self._decision

    async def pending_announcements(self):
        if self._raises:
            from voice_gateway.taskclient import TaskServerError

            raise TaskServerError("连不上")
        return [self._task, *self._queue]

    async def mark_announced(self, task_id, *, status=None):
        if task_id in self.fail_marks:
            from voice_gateway.taskclient import TaskServerError

            raise TaskServerError("销账写不进去")
        self.marked.append(task_id)
