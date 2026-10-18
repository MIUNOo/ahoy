# SPDX-License-Identifier: AGPL-3.0-only
"""意图路由测试。

这一层决定电话里说的话变成什么动作，其中「确认」的判定是安全边界的一部分：
误把随口的「好的」当成放行，就等于替用户批准了一次危险操作。
"""

from __future__ import annotations

import pytest

from voice_gateway.dialog import DialogRouter, Intent, classify
from voice_gateway.taskclient import (
    PendingConfirmation,
    PendingDecision,
    SpokenReply,
    TaskServerError,
)


class FakeClient:
    def __init__(
        self,
        *,
        fail: bool = False,
        waiting: list[str] | None = None,
        fail_on_approve: bool = False,
    ) -> None:
        self._fail_on_approve = fail_on_approve
        self.auto_toggles = 0
        self.auto_enabled_flag = False
        self.dispatched: list[tuple[str, str]] = []
        # 派活时带过去的 agent 会话；服务端回说落在了哪个会话里
        self.dispatched_sessions: list[str | None] = []
        self.landed_session: str | None = None
        self.approved: list[str] = []
        self.denied: list[str] = []
        self.status_calls = 0
        self._fail = fail
        # 服务端还在等确认的任务，按顺序发放
        self._waiting = list(waiting or [])

    async def auto_enabled(self):
        self._maybe_fail()
        return self.auto_enabled_flag

    async def toggle_auto(self):
        self._maybe_fail()
        self.auto_toggles += 1
        self.auto_enabled_flag = not self.auto_enabled_flag
        if self.auto_enabled_flag:
            # 打开时服务端会把堆积的待确认一并放行
            self.approved.extend(self._waiting)
            self._waiting.clear()
            return SpokenReply(spoken="自动批准已打开。")
        return SpokenReply(spoken="自动批准已关闭。")

    async def pending_confirmation(self):
        self._maybe_fail()
        if not self._waiting:
            return None
        return PendingConfirmation(
            task_id=self._waiting[0],
            count=len(self._waiting),
            instruction="干活",
            pending_action="要执行 rm",
            spoken="要我继续吗？",
        )

    async def pending_decision(self):
        # DialogRouter.arm() 现在统一走这个查询（confirm/plan/choice 三选一），
        # 这个假客户端只模拟 confirm 场景，直接照抄 pending_confirmation 的数据。
        self._maybe_fail()
        if not self._waiting:
            return None
        return PendingDecision(
            kind="confirm",
            task_id=self._waiting[0],
            prompt="要执行 rm",
            options=(),
            count=len(self._waiting),
        )

    def _consume(self, task_id):
        if task_id in self._waiting:
            self._waiting.remove(task_id)

    def _maybe_fail(self):
        if self._fail:
            raise TaskServerError("连不上")

    async def dispatch(self, instruction, caller_id, agent_session_id=None):
        self._maybe_fail()
        self.dispatched.append((instruction, caller_id))
        self.dispatched_sessions.append(agent_session_id)
        return SpokenReply(
            spoken="收到，完成之后回拨给你。",
            task_id="t-1",
            status="queued",
            agent_session_id=self.landed_session,
        )

    async def status(self):
        self._maybe_fail()
        self.status_calls += 1
        return SpokenReply(spoken="正在做：补全 README。")

    async def approve(self, task_id):
        self._maybe_fail()
        if self._fail_on_approve:
            raise TaskServerError("放行失败")
        self.approved.append(task_id)
        self._consume(task_id)
        return SpokenReply(spoken="好的，我继续。", task_id=task_id, status="running")

    async def deny(self, task_id):
        self._maybe_fail()
        self.denied.append(task_id)
        self._consume(task_id)
        return SpokenReply(spoken="好的，已经取消了。", task_id=task_id, status="cancelled")


class TestClassifyHangup:
    @pytest.mark.parametrize(
        "text", ["再见", "拜拜", "先挂了", "没事了", "就这样吧", "结束通话"]
    )
    def test_hangup_phrases(self, text):
        assert classify(text).intent is Intent.HANGUP

    def test_hangup_wins_over_dispatch(self):
        """想结束时不该再被派活逻辑截住。"""
        assert classify("帮我看看日志，算了先这样").intent is Intent.HANGUP


class TestClassifyStatus:
    @pytest.mark.parametrize(
        "text",
        ["现在进度怎么样", "在忙什么", "干到哪了", "好了没", "几个任务在跑", "什么情况"],
    )
    def test_status_phrases(self, text):
        assert classify(text).intent is Intent.STATUS


class TestClassifyConfirmation:
    @pytest.mark.parametrize("text", ["可以", "好的", "继续", "同意", "没问题", "去吧"])
    def test_approve_only_when_awaiting(self, text):
        assert classify(text, awaiting_confirmation=True).intent is Intent.APPROVE
        # 没有待确认任务时，同样的话是派活而不是放行 —— 这是安全边界
        assert classify(text, awaiting_confirmation=False).intent is Intent.DISPATCH

    @pytest.mark.parametrize("text", ["不要", "别动", "取消", "算了", "不用了", "停"])
    def test_deny_only_when_awaiting(self, text):
        assert classify(text, awaiting_confirmation=True).intent is Intent.DENY

    @pytest.mark.parametrize(
        "text",
        ["不用了", "不行", "不可以", "不同意", "不批准", "不要继续", "别执行", "没问题吧不可以"],
    )
    def test_denial_is_never_read_as_approval(self, text):
        """安全关键：把「不可以」读成同意，等于替用户批准了一次危险操作。

        这些说法里都嵌着肯定词（可以／同意／批准／继续／执行／没问题），
        靠先判否决 + 肯定词前的否定字断言两重防护挡住。
        """
        assert classify(text, awaiting_confirmation=True).intent is Intent.DENY

    def test_negation_prefix_blocks_approval_even_if_deny_misses(self):
        """第二重防护单独验证：即便否决模式漏了某种说法，也不能误判成同意。"""
        from voice_gateway.dialog import _APPROVE

        assert _APPROVE.search("可以")
        assert not _APPROVE.search("不可以")
        assert not _APPROVE.search("别继续")


class TestClassifyDispatch:
    @pytest.mark.parametrize(
        "text",
        [
            "帮我把 README 补全",
            "跑一下测试",
            "看看昨天的提交改了什么",
            "给这个函数加上类型标注",
        ],
    )
    def test_anything_else_is_a_task(self, text):
        decision = classify(text)
        assert decision.intent is Intent.DISPATCH
        assert decision.instruction == text

    def test_instruction_is_passed_through_verbatim(self):
        """派活内容不做任何加工 —— 理解交给 Claude Code。"""
        text = "  把部署章节补一段 Tailscale 说明  "
        assert classify(text).instruction == text.strip()

    def test_empty_input(self):
        assert classify("   ").intent is Intent.DISPATCH
        assert classify("   ").instruction == ""


class TestRouter:
    async def test_dispatch_forwards_the_instruction(self):
        client = FakeClient()
        router = DialogRouter(client, "1000")

        spoken = await router("帮我补全 README")
        assert client.dispatched == [("帮我补全 README", "1000")]
        assert "回拨" in spoken

    async def test_status_query(self):
        client = FakeClient()
        spoken = await DialogRouter(client, "1000")("现在进度怎么样")
        assert client.status_calls == 1
        assert "补全 README" in spoken

    async def test_hangup_sets_the_flag(self):
        router = DialogRouter(FakeClient(), "1000")
        spoken = await router("再见")
        assert router.should_hang_up is True
        assert spoken

    async def test_approval_targets_the_pending_task(self):
        client = FakeClient()
        router = DialogRouter(client, "1000")
        router.expect_confirmation("t-42")

        await router("可以")
        assert client.approved == ["t-42"]
        assert router.pending_task_id is None, "放行后必须清掉，否则下一句还会误判"

    async def test_denial_targets_the_pending_task(self):
        client = FakeClient()
        router = DialogRouter(client, "1000")
        router.expect_confirmation("t-42")

        await router("算了")
        assert client.denied == ["t-42"]
        assert router.pending_task_id is None

    async def test_yes_without_a_pending_task_becomes_a_task(self):
        """没有待确认任务时说「可以」，不能凭空放行任何东西。"""
        client = FakeClient()
        await DialogRouter(client, "1000")("可以")
        assert client.approved == []
        assert client.dispatched

    async def test_confirmation_is_consumed_once(self):
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "1000")
        router.expect_confirmation("t-1")

        await router("可以")
        await router("可以")
        assert client.approved == ["t-1"]
        assert len(client.dispatched) == 1  # 第二句变成了派活


class TestServerSideConfirmation:
    """待确认状态必须来自服务端，不能只活在一次通话里。

    实测教训：用户挂断后重新打进来是一通新通话、一个新 router，
    「可以」永远匹配不到放行分支 —— 四个任务因此卡死，用户说了确认也没人接。
    """

    async def test_arm_picks_up_a_task_waiting_on_the_server(self):
        client = FakeClient(waiting=["t-9"])
        router = DialogRouter(client, "1000")

        assert await router.arm() == 1
        assert router.pending_task_id == "t-9"

    async def test_a_fresh_call_can_approve_what_an_earlier_call_left(self):
        """这正是之前失败的场景：回拨里没批准，重新打进来批准。"""
        client = FakeClient(waiting=["t-9"])
        router = DialogRouter(client, "1000")   # 全新的 router，模拟新通话

        await router.arm()
        await router("可以")
        assert client.approved == ["t-9"]

    async def test_arm_reports_zero_when_nothing_waits(self):
        router = DialogRouter(FakeClient(), "1000")
        assert await router.arm() == 0
        assert router.pending_task_id is None

    async def test_backend_failure_during_arm_is_survived(self):
        router = DialogRouter(FakeClient(fail=True), "1000")
        assert await router.arm() == 0

    async def test_next_waiting_task_is_armed_after_approving(self):
        """一次通话里要能连续批准多个，不必挂断重拨。"""
        client = FakeClient(waiting=["t-1", "t-2"])
        router = DialogRouter(client, "1000")
        await router.arm()

        reply = await router("可以")
        assert client.approved == ["t-1"]
        assert "还有 1 个" in reply
        assert router.pending_task_id == "t-2"

        await router("可以")
        assert client.approved == ["t-1", "t-2"]

    async def test_approving_with_nothing_pending_says_so(self):
        router = DialogRouter(FakeClient(), "1000")
        router.pending_task_id = None
        # 直接构造 APPROVE 意图（正常情况下 classify 不会给出）
        from voice_gateway.dialog import Decision, Intent

        assert "没有需要确认" in await router._dispatch(Decision(Intent.APPROVE))


class TestHotkeys:
    """按键不经过 ASR，收到就是收到 —— 这正是它比语音确认可靠的地方。"""

    async def test_one_approves(self):
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "1000")
        await router.arm()

        await router.handle_dtmf("1")
        assert client.approved == ["t-1"]

    async def test_two_denies(self):
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "1000")
        await router.arm()

        await router.handle_dtmf("2")
        assert client.denied == ["t-1"]

    async def test_three_reads_status(self):
        client = FakeClient()
        await DialogRouter(client, "1000").handle_dtmf("3")
        assert client.status_calls == 1

    async def test_star_hangs_up(self):
        router = DialogRouter(FakeClient(), "1000")
        await router.handle_dtmf("*")
        assert router.should_hang_up is True

    async def test_zero_repeats_what_is_awaiting_approval(self):
        """按 0 通常是没听清要批准什么，不是想再听一遍客套话。"""
        client = FakeClient(waiting=["t-1"])
        reply = await DialogRouter(client, "1000").handle_dtmf("0")
        assert "要执行 rm" in reply
        assert "按 1" in reply

    async def test_zero_falls_back_to_the_last_reply(self):
        client = FakeClient()
        router = DialogRouter(client, "1000")
        first = await router("帮我干活")
        assert await router.handle_dtmf("0") == first

    async def test_repeat_with_nothing_said_yet(self):
        assert await DialogRouter(FakeClient(), "1000").handle_dtmf("0")

    async def test_repeated_presses_while_deciding_say_so(self):
        """电话上听不到反馈就会重复按。那几下曾经答"没有需要确认的任务"——
        明明刚批准成功，用户以为没按上。"""
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "1000")
        await router.arm()
        router._deciding = True

        reply = await router.handle_dtmf("1")
        assert "稍等" in reply
        assert client.approved == [], "处理中不该重复提交"

    async def test_deciding_flag_is_cleared_after_a_failure(self):
        """后台调用失败也要放开挡板，否则整通电话再也批准不了。"""
        client = FakeClient(waiting=["t-1"], fail_on_approve=True)
        router = DialogRouter(client, "1000")
        await router.arm()

        await router.handle_dtmf("1")
        assert router._deciding is False

    async def test_unbound_key_explains_the_hotkeys(self):
        reply = await DialogRouter(FakeClient(), "1000").handle_dtmf("7")
        assert "1" in reply and "批准" in reply

    async def test_pressing_one_arms_from_the_server_if_needed(self):
        """没先 arm 也能用：按下去时再问一次服务端。"""
        client = FakeClient(waiting=["t-5"])
        router = DialogRouter(client, "1000")   # 没有 arm

        await router.handle_dtmf("1")
        assert client.approved == ["t-5"]

    async def test_pressing_one_with_nothing_pending_says_so(self):
        client = FakeClient()
        reply = await DialogRouter(client, "1000").handle_dtmf("1")
        assert "没有需要确认" in reply
        assert client.approved == []

    async def test_five_toggles_auto(self):
        client = FakeClient()
        reply = await DialogRouter(client, "1000").handle_dtmf("5")
        assert client.auto_toggles == 1
        assert reply

    async def test_five_toggles_back(self):
        client = FakeClient()
        router = DialogRouter(client, "1000")
        await router.handle_dtmf("5")
        await router.handle_dtmf("5")
        assert client.auto_toggles == 2
        assert client.auto_enabled_flag is False

    async def test_a_key_never_becomes_a_task(self):
        """按键绝不能被当成派活 —— 那会凭空造出一个任务。"""
        client = FakeClient()
        for digit in ("1", "2", "3", "0", "*", "7"):
            await DialogRouter(client, "1000").handle_dtmf(digit)
        assert client.dispatched == []

    async def test_backend_failure_is_spoken_not_raised(self):
        """后台连不上时电话不能变哑巴。"""
        spoken = await DialogRouter(FakeClient(fail=True), "1000")("干活")
        assert spoken
        assert "连不上" in spoken

    async def test_empty_utterance_stays_silent(self):
        assert await DialogRouter(FakeClient(), "1000")("   ") is None


class TestAgentSessionBinding:
    """派活归哪个 agent 会话。

    命名注意：这里的"会话"是 task-server 的 Session（一条 Claude 对话），
    不是 CallSession（一通电话）。
    """

    async def test_dispatch_carries_the_bound_session(self):
        client = FakeClient()
        router = DialogRouter(client, "1000", agent_session_id="s1")
        await router("帮我补全 README")
        assert client.dispatched_sessions == ["s1"]

    async def test_the_phone_path_sends_none(self):
        """电话入口没有选会话的 UI，留空让服务端落到「最近活跃」的那个。"""
        client = FakeClient()
        router = DialogRouter(client, "1000")
        await router("帮我补全 README")
        assert client.dispatched_sessions == [None]

    async def test_the_server_choice_is_remembered_and_announced(self):
        """服务端替我们选了会话就记下来，并喊一声——App 的终端页要靠它知道
        该订哪条 transcript。"""
        client = FakeClient()
        client.landed_session = "s7"
        router = DialogRouter(client, "1000")
        told: list[str] = []

        async def on_agent_session(agent_session_id: str) -> None:
            told.append(agent_session_id)

        router.on_agent_session = on_agent_session
        await router("帮我补全 README")
        assert router.agent_session_id == "s7"
        assert told == ["s7"]

        # 第二句就带着它派，不再重复通知
        await router("再改一行")
        assert client.dispatched_sessions == [None, "s7"]
        assert told == ["s7"]


class TestAppPathOnlyKeysDecide:
    """App 路径（2026-09-28 晚）：批准只认按键 / 屏幕按钮 / 自动模式，
    说出口的话不再被当成批准，也不在等批准时派成新任务。"""

    async def test_saying_approve_does_not_approve(self):
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "app", voice_decisions=False)
        await router.arm()
        await router("批准。")
        assert client.approved == [] and client.denied == []

    async def test_saying_anything_while_waiting_is_not_dispatched(self):
        """真机：「批准。」「嗯。」被派成两个新任务，排在等批准的那个后面。"""
        from voice_gateway.dialog import WAITING_IGNORES_VOICE

        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "app", voice_decisions=False)
        router.awaiting_decision = lambda: True
        for text in ("批准。", "嗯。", "帮我看看日志"):
            assert await router(text) == WAITING_IGNORES_VOICE
        assert client.dispatched == []
        assert client.approved == []

    async def test_after_a_successful_interrupt_the_next_sentence_is_dispatched(self):
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "app", voice_decisions=False)
        router.awaiting_decision = lambda: True
        router.note_interrupted()
        await router("改成用 Go 写")
        assert client.dispatched == [("改成用 Go 写", "app")]
        # 只放行这一句
        assert await router("再加个测试") != "收到，完成之后回拨给你。"
        assert len(client.dispatched) == 1

    async def test_status_still_works_while_waiting(self):
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "app", voice_decisions=False)
        router.awaiting_decision = lambda: True
        await router("现在进度怎么样")
        assert client.status_calls == 1

    async def test_dialpad_still_approves(self):
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "app", voice_decisions=False)
        await router.handle_dtmf("1")
        assert client.approved == ["t-1"]

    async def test_dialpad_refreshes_a_stale_decision_first(self):
        """屏幕按钮先把 t-1 批掉了，手上的 pending 过期；按 1 该批的是新的 t-2。"""
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "app", voice_decisions=False)
        await router.arm()
        client._waiting = ["t-2"]
        await router.handle_dtmf("1")
        assert client.approved == ["t-2"]

    async def test_phone_path_keeps_voice_approval(self):
        """SIP 电话那条老路不变：没有屏幕按钮，「可以」仍能放行。"""
        client = FakeClient(waiting=["t-1"])
        router = DialogRouter(client, "1000")
        await router.arm()
        await router("可以")
        assert client.approved == ["t-1"]


class TestAppDecisionPrompt:
    def test_confirm_prompt_ends_with_the_three_keys(self):
        from voice_gateway.dialog import APP_DECISION_HELP, render_announcement
        from voice_gateway.taskclient import PendingAnnouncement

        item = PendingAnnouncement(
            task_id="t-1", status="needs_confirm", announcement="要我删掉它吗？", instruction="x"
        )
        script = render_announcement(item, confirm_help=APP_DECISION_HELP)
        assert APP_DECISION_HELP == "按 1 批准，按 2 拒绝，按 5 以后都自动批准。"
        assert script == "要我删掉它吗？ 按 1 批准，按 2 拒绝，按 5 以后都自动批准。 汇报完毕。"

    def test_the_key_sentence_is_a_cached_tail(self):
        from voice_gateway.dialog import APP_DECISION_HELP, WAITING_IGNORES_VOICE
        from voice_gateway.tts_cache import is_fixed, split_fixed

        parts = split_fixed(f"要我删掉它吗？ {APP_DECISION_HELP} 汇报完毕。")
        assert parts == [
            ("要我删掉它吗？", False),
            (APP_DECISION_HELP, True),
            ("汇报完毕。", True),
        ]
        assert is_fixed(WAITING_IGNORES_VOICE)
