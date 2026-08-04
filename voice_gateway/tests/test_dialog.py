"""意图路由测试。

这一层决定电话里说的话变成什么动作，其中「确认」的判定是安全边界的一部分：
误把随口的「好的」当成放行，就等于替用户批准了一次危险操作。
"""

from __future__ import annotations

import pytest

from voice_gateway.dialog import DialogRouter, Intent, classify
from voice_gateway.taskclient import SpokenReply, TaskServerError


class FakeClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.dispatched: list[tuple[str, str]] = []
        self.approved: list[str] = []
        self.denied: list[str] = []
        self.status_calls = 0
        self._fail = fail

    def _maybe_fail(self):
        if self._fail:
            raise TaskServerError("连不上")

    async def dispatch(self, instruction, caller_id):
        self._maybe_fail()
        self.dispatched.append((instruction, caller_id))
        return SpokenReply(spoken="收到，完成之后回拨给你。", task_id="t-1", status="queued")

    async def status(self):
        self._maybe_fail()
        self.status_calls += 1
        return SpokenReply(spoken="正在做：补全 README。")

    async def approve(self, task_id):
        self._maybe_fail()
        self.approved.append(task_id)
        return SpokenReply(spoken="好的，我继续。", task_id=task_id, status="running")

    async def deny(self, task_id):
        self._maybe_fail()
        self.denied.append(task_id)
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
        client = FakeClient()
        router = DialogRouter(client, "1000")
        router.expect_confirmation("t-1")

        await router("可以")
        await router("可以")
        assert client.approved == ["t-1"]
        assert len(client.dispatched) == 1  # 第二句变成了派活

    async def test_backend_failure_is_spoken_not_raised(self):
        """后台连不上时电话不能变哑巴。"""
        spoken = await DialogRouter(FakeClient(fail=True), "1000")("干活")
        assert spoken
        assert "连不上" in spoken

    async def test_empty_utterance_stays_silent(self):
        assert await DialogRouter(FakeClient(), "1000")("   ") is None
