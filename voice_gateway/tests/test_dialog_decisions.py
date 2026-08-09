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
