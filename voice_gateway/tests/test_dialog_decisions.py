# SPDX-License-Identifier: AGPL-3.0-only
"""按键表随待决策改写。

用户选的是"临时占用 1234"：有问题挂着时 1234 变成选项，答完恢复原义。
所以播报必须每次都逐个念出数字含义 —— 用户记不住动态表，也不该记。
"""

from __future__ import annotations

import pytest

from voice_gateway.dialog import DialogRouter, Intent, hotkeys_for
from voice_gateway.taskclient import PendingDecision, SpokenReply


class TestDigitRemapping:
    def test_without_a_pending_choice_1_approves(self):
        assert hotkeys_for(None)["1"] is Intent.APPROVE

    def test_4_toggles_plan_mode_normally(self):
        assert hotkeys_for(None)["4"] is Intent.PLAN

    def test_with_a_pending_choice_1234_select_options(self):
        keys = hotkeys_for("choice")
        assert all(keys[d] is Intent.CHOOSE for d in "1234")

    def test_choice_does_not_steal_hangup_or_repeat(self):
        """挂断和重听在任何状态下都得留着 —— 听不懂时的退路。"""
        keys = hotkeys_for("choice")
        assert keys["*"] is Intent.HANGUP
        assert keys["0"] is Intent.REPEAT

    def test_plan_pending_adds_read_full_plan(self):
        assert hotkeys_for("plan")["7"] is Intent.READ_PLAN

    def test_plan_pending_keeps_1_as_approve(self):
        assert hotkeys_for("plan")["1"] is Intent.APPROVE


class FakeDecisionClient:
    """只实现这个文件需要的部分，参照 test_dialog.py 里 FakeClient 的写法。"""

    def __init__(self, *, options: tuple[str, ...] = ("甲", "乙")) -> None:
        self._options = options
        self.chosen: list[tuple[str, int]] = []

    async def pending_decision(self):
        return PendingDecision(
            kind="choice",
            task_id="t-1",
            prompt="选哪个？",
            options=self._options,
            count=1,
        )

    async def choose(self, task_id, index):
        self.chosen.append((task_id, index))
        return SpokenReply(spoken="好的，继续。", task_id=task_id, status="running")


@pytest.fixture
async def router_with_two_options():
    router = DialogRouter(FakeDecisionClient(), "1000")
    await router.arm()
    return router


class TestOutOfRangeChoice:
    async def test_it_says_how_many_options_there_are(self, router_with_two_options):
        """按了个不存在的选项，得说清楚有几个可选 —— 只回"无效"用户不知道该按什么。"""
        reply = await router_with_two_options.handle_dtmf("4")
        assert "两个" in reply or "2" in reply

    async def test_the_choice_stays_pending(self, router_with_two_options):
        """按错不该把待决策消费掉，否则这个任务就永远卡住了。"""
        await router_with_two_options.handle_dtmf("4")
        assert router_with_two_options.pending is not None


class FakePlanClient:
    """挂着一份待批计划的服务端。"""

    def __init__(self, *, plan: str = "先改 dialog，再补测试。") -> None:
        self._plan = plan
        self.plan_reads: list[str] = []

    async def pending_decision(self):
        return PendingDecision(
            kind="plan", task_id="t-plan", prompt="要改三个文件。", options=(), count=1
        )

    async def plan_text(self, task_id):
        self.plan_reads.append(task_id)
        return self._plan


class TestRepeatUnderADecision:
    """按 0 重听在 plan/choice 下不能是死胡同 —— 播报里明写着"按 0 重听"。

    原来 REPEAT 只问 `/pending-confirmation`，而那个端点只报 needs_confirm：
    choice/plan 挂着时它返回 None，于是退回 `_last_spoken`；可开场播报是
    `CallSession` 直接念的，从没经过 `_dispatch`，此刻 `_last_spoken` 是
    None，用户听到的是"刚才没说什么。"
    """

    async def test_repeat_reads_the_options_again(self, router_with_two_options):
        reply = await router_with_two_options.handle_dtmf("0")
        assert "按 1 选甲" in reply
        assert "按 2 选乙" in reply
        assert "刚才没说什么" not in reply

    async def test_repeat_does_not_consume_the_choice(self, router_with_two_options):
        """重听是"读"不是"决策"，念完还得能按数字选。"""
        await router_with_two_options.handle_dtmf("0")
        assert router_with_two_options.pending is not None

    async def test_repeat_reads_the_plan_hotkeys_again(self):
        router = DialogRouter(FakePlanClient(), "1000")
        await router.arm()

        reply = await router.handle_dtmf("0")
        assert "要改三个文件。" in reply
        assert "按 1" in reply and "按 7" in reply

    async def test_repeat_arms_from_the_server_if_needed(self):
        """没先 arm 也能重听：按下去时再问一次服务端，和按 1 一样。"""
        router = DialogRouter(FakeDecisionClient(), "1000")   # 没有 arm

        reply = await router.handle_dtmf("0")
        assert "按 1 选甲" in reply


class TestReadingTheFullPlan:
    async def test_the_full_plan_is_signed_off(self):
        """按 7 念的也是一段汇报 —— 电话里没有进度条，得让用户知道念完了。"""
        from voice_gateway.dialog import REPORT_DONE

        router = DialogRouter(FakePlanClient(), "1000")
        await router.arm()

        reply = await router.handle_dtmf("7")
        assert "先改 dialog" in reply
        assert reply.endswith(REPORT_DONE)

    async def test_an_empty_plan_says_so_without_a_sign_off(self):
        router = DialogRouter(FakePlanClient(plan=""), "1000")
        await router.arm()
        assert await router.handle_dtmf("7") == "计划内容是空的。"

    async def test_reading_does_not_consume_the_plan(self):
        """念完全文之后用户还得按 1 批准或 2 否决。"""
        router = DialogRouter(FakePlanClient(), "1000")
        await router.arm()
        await router.handle_dtmf("7")
        assert router.pending is not None


class TestVoiceApprovalWhileAChoiceIsPending:
    """choice 挂着时说"可以"不该变成一次假的后台故障。

    `classify()` 的 `awaiting_confirmation` 由 `pending_task_id` 派生，而它
    对 choice 同样为真，所以"可以"会走到 APPROVE 分支：先把 pending 清空，
    再调 approve()，服务端的 `_APPROVABLE_STATUSES` 不含 needs_choice → 409
    → 用户听到"抱歉，后台服务连不上"。而且 pending 已经没了，紧接着按 1
    会再来一次 409。
    """

    async def test_it_points_at_the_number_keys(self, router_with_two_options):
        reply = await router_with_two_options("可以")
        assert "数字" in reply
        assert "连不上" not in reply

    async def test_it_reads_the_options_again(self, router_with_two_options):
        reply = await router_with_two_options("可以")
        assert "按 1 选甲" in reply

    async def test_the_choice_survives(self, router_with_two_options):
        """pending 被清掉的话，紧接着按 1 会再撞一次 409，这个任务就废了。"""
        await router_with_two_options("可以")
        assert router_with_two_options.pending is not None

        await router_with_two_options.handle_dtmf("1")
        assert router_with_two_options._client.chosen == [("t-1", 1)]

    async def test_a_verbal_denial_is_handled_the_same_way(self, router_with_two_options):
        """否决同理：choice 场景里没有独立的否决键，2 是"选乙"。"""
        reply = await router_with_two_options("算了")
        assert "数字" in reply
        assert router_with_two_options.pending is not None
