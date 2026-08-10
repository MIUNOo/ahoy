"""plan 与 choice 在执行器里的行为。

护栏优先：轮次上限对应的是"打了 15 通电话"那类 bug——每一轮决策都是
一次完整 claude 调用加一通电话，没有上限就是电话轰炸。
"""

from __future__ import annotations

import pytest

from task_server.executor import MAX_APPROVAL_ROUNDS, MAX_DECISION_ROUNDS
from task_server.policy import CONFIRM_MARKER, PLAN_SUMMARY_MARKER
from task_server.runner import RunResult
from task_server.store import TaskStatus


# claude 三条失败路径各自产出的 RunResult，形状照抄 runner.run_task 的返回：
# 超时是 timed_out + 空 result_text；非零退出和 is_error 都只有 error，
# result_text 可能是空的，也可能是半截文本。
_FAILURES = {
    "超时": RunResult(
        ok=False, result_text="", error="任务执行超过 900 秒，已中止", timed_out=True
    ),
    "非零退出": RunResult(ok=False, result_text="", error="claude 退出码 1"),
    "is_error": RunResult(
        ok=False, result_text="我看了一半就", error="claude 返回错误"
    ),
}


class TestPlanDispatch:
    async def test_plan_mode_task_lands_in_needs_plan(
        self, executor, store, fake_claude, workdir
    ):
        executor.plan_mode.set(True)
        fake_claude.result = "详细计划正文\nPLAN_SUMMARY: 要改三个文件。"
        task = store.create("干活", workdir, "1000")

        await executor.run_once()
        await executor.wait_idle()

        assert store.get(task.id).status is TaskStatus.NEEDS_PLAN

    async def test_the_summary_becomes_the_announcement(
        self, executor, store, fake_claude, workdir
    ):
        executor.plan_mode.set(True)
        fake_claude.result = "正文\nPLAN_SUMMARY: 要改三个文件。"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        assert "要改三个文件" in store.get(task.id).announcement

    async def test_planning_actually_invokes_the_readonly_toolset(
        self, executor, store, fake_claude, workdir
    ):
        """计划阶段不许有写工具——这是只读的唯一保证。

        断言的是**执行器真的这么调了**，而不是常量本身长什么样。
        常量的形状由 test_policy.py 负责，在这里重复断言等于什么都没测。
        """
        executor.plan_mode.set(True)
        fake_claude.result = "计划\nPLAN_SUMMARY: 摘要"
        store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        tools = fake_claude.last_allowed_tools
        assert "Write" not in tools
        assert "Edit" not in tools
        assert "Read" in tools

    async def test_full_plan_is_kept_for_reading_aloud(
        self, executor, store, fake_claude, workdir
    ):
        executor.plan_mode.set(True)
        fake_claude.result = "第一步做这个\nPLAN_SUMMARY: 摘要"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        plan = store.get(task.id).plan_text
        assert "第一步做这个" in plan
        assert "PLAN_SUMMARY" not in plan, "协议行不该念给用户听"

    async def test_missing_summary_falls_back(
        self, executor, store, fake_claude, workdir
    ):
        """模型不守协议时不能让任务失败。"""
        executor.plan_mode.set(True)
        fake_claude.result = "就是一段计划，没有按格式输出摘要。"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        current = store.get(task.id)
        assert current.status is TaskStatus.NEEDS_PLAN
        assert current.announcement

    async def test_the_plan_protocol_prompt_reaches_claude(
        self, executor, store, fake_claude, workdir
    ):
        """只赋值不传是这条链上最容易漏的一环，漏了模型永远不输出摘要标记。"""
        executor.plan_mode.set(True)
        fake_claude.result = "计划\nPLAN_SUMMARY: 摘要"
        store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        assert PLAN_SUMMARY_MARKER in fake_claude.last_system_prompt

    async def test_approving_a_plan_resumes_for_real_work_with_shell(
        self, executor, store, fake_claude, workdir
    ):
        """批准计划就等于批准执行它描述的动作——授予 shell，且续跑不再是只读。

        走的是现有 approve()：pending_action 对 plan 任务恒为空，
        escalation_for("") 对空串返回只含 Bash 的元组，这正是规格要的效果。
        """
        executor.plan_mode.set(True)
        fake_claude.result = "计划\nPLAN_SUMMARY: 摘要"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()
        assert store.get(task.id).status is TaskStatus.NEEDS_PLAN

        fake_claude.result = "干完了。"
        started = await executor.approve(task.id)
        assert started.status is TaskStatus.RUNNING
        await executor.wait_idle()

        done = store.get(task.id)
        assert done.status is TaskStatus.DONE
        # 续跑不再是计划阶段，写工具必须回来，否则永远干不完
        assert "Write" in fake_claude.last_allowed_tools

    async def test_approving_a_plan_does_not_spend_approval_rounds(
        self, executor, store, fake_claude, workdir
    ):
        """approval_rounds 专门识别"批准了还是执行不了"的确认死循环，
        批一次计划和这个语义无关，不该跟着占用这个预算。

        复现过的 bug：批一次计划（approval_rounds 被错误地累加到 1），
        紧接着只经历**一次**真实的重复索权就被误判成"批准了还是执行不了"，
        提前失败——而那其实只是第一次真实重复。
        """
        executor.plan_mode.set(True)
        fake_claude.result = "计划\nPLAN_SUMMARY: 摘要"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()
        assert store.get(task.id).status is TaskStatus.NEEDS_PLAN

        # 批准计划——不该动 approval_rounds
        fake_claude.result = f"{CONFIRM_MARKER} 需要清理构建产物"
        await executor.approve(task.id)
        await executor.wait_idle()
        after_plan_approval = store.get(task.id)
        assert after_plan_approval.status is TaskStatus.NEEDS_CONFIRM
        assert after_plan_approval.approval_rounds == 0

        # 第一次真实的重复索权：批准之后应该还在等，不该被提前判失败
        await executor.approve(task.id)
        await executor.wait_idle()
        current = store.get(task.id)
        assert current.status is TaskStatus.NEEDS_CONFIRM, (
            "只批准过一次真实确认，approval_rounds 应该是 1，"
            f"不到 MAX_APPROVAL_ROUNDS={MAX_APPROVAL_ROUNDS}，不该被判失败"
        )
        assert current.approval_rounds == 1

    async def test_denying_a_plan_cancels_the_task(
        self, executor, store, fake_claude, workdir
    ):
        """按 2 否决计划——design doc 里明确写了这个键，不能只有批准没有否决。"""
        executor.plan_mode.set(True)
        fake_claude.result = "计划\nPLAN_SUMMARY: 摘要"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()
        assert store.get(task.id).status is TaskStatus.NEEDS_PLAN

        cancelled = await executor.deny(task.id)
        assert cancelled.status is TaskStatus.CANCELLED

    async def test_approve_all_sweeps_up_plans_too(
        self, executor, store, fake_claude, workdir
    ):
        """打开 auto 时的批量放行不该漏掉堆积的待批计划。"""
        executor.plan_mode.set(True)
        fake_claude.result = "计划\nPLAN_SUMMARY: 摘要"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()
        assert store.get(task.id).status is TaskStatus.NEEDS_PLAN

        fake_claude.result = "干完了。"
        started = await executor.approve_all()
        await executor.wait_idle()

        assert [t.id for t in started] == [task.id]
        assert store.get(task.id).status is TaskStatus.DONE


class TestFailuresAreNotDisguisedAsDecisions:
    """claude 跑失败了就是失败，不能被当成"计划好了"或"要你选一个"。

    这条链最初是断的，后果是任务永久卡死：失败时 result_text 是空串或
    半截文本，被当成计划落库之后 error 丢了、announcement 是空的，任务
    进 pending_announcements() 却被网关的 _should_call() 以"没有播报稿"
    跳过 —— 永远不回拨、永远不转终态，只在 list_active() 里挂着。
    默认超时 900 秒，这不是边角场景。
    """

    @pytest.mark.parametrize("label", list(_FAILURES))
    async def test_a_failed_plan_run_lands_in_failed(
        self, executor, store, fake_claude, workdir, label
    ):
        executor.plan_mode.set(True)
        fake_claude.run_result = _FAILURES[label]
        task = store.create("干活", workdir, "1000")

        await executor.run_once()
        await executor.wait_idle()

        current = store.get(task.id)
        assert current.status is TaskStatus.FAILED, f"{label} 被伪装成了计划"
        assert current.error, "失败原因不能被丢掉"

    @pytest.mark.parametrize("label", list(_FAILURES))
    async def test_a_failed_plan_run_still_has_something_to_say(
        self, executor, store, fake_claude, workdir, label
    ):
        """播报稿为空就等于永远不回拨——网关那边直接 skip 掉没有播报稿的条目。"""
        executor.plan_mode.set(True)
        fake_claude.run_result = _FAILURES[label]
        task = store.create("干活", workdir, "1000")

        await executor.run_once()
        await executor.wait_idle()

        assert store.get(task.id).announcement

    async def test_a_failed_run_that_mentions_choice_markers_still_fails(
        self, executor, store, fake_claude, workdir
    ):
        """失败输出里带 NEEDS_CHOICE 也是失败。

        半截输出里出现协议标记完全可能——模型正准备提问时被超时掐断就是
        这个形状。按标记优先的话任务会进 needs_choice，用户接到一通"选
        哪个"的电话，而这一轮其实什么都没跑成。
        """
        fake_claude.run_result = RunResult(
            ok=False,
            result_text="NEEDS_CHOICE: 用哪种？\nCHOICE: 甲\nCHOICE: 乙",
            error="claude 退出码 1",
        )
        task = store.create("干活", workdir, "1000")

        await executor.run_once()
        await executor.wait_idle()

        current = store.get(task.id)
        assert current.status is TaskStatus.FAILED
        assert current.error

    async def test_a_failed_plan_run_does_not_spend_a_decision_round(
        self, executor, store, fake_claude, workdir
    ):
        """失败不是一次"停下来问用户"，不该占用决策预算。"""
        executor.plan_mode.set(True)
        fake_claude.run_result = _FAILURES["超时"]
        task = store.create("干活", workdir, "1000")

        await executor.run_once()
        await executor.wait_idle()

        assert store.get(task.id).decision_rounds == 0


class TestChoice:
    async def test_choice_records_the_files_changed_before_it_asked(
        self, executor, store, fake_claude, workdir
    ):
        """停下来提问之前那一轮改过的文件不能缺席——confirm/done 都落了这个字段。"""
        fake_claude.run_result = RunResult(
            ok=True,
            result_text="NEEDS_CHOICE: 用哪种？\nCHOICE: 甲\nCHOICE: 乙",
            session_id="fake-session",
            changed_files=["a.py", "b.py"],
        )
        task = store.create("干活", workdir, "1000")

        await executor.run_once()
        await executor.wait_idle()

        current = store.get(task.id)
        assert current.status is TaskStatus.NEEDS_CHOICE
        assert current.changed_files == ["a.py", "b.py"]

    async def test_choice_lands_in_needs_choice(
        self, executor, store, fake_claude, workdir
    ):
        fake_claude.result = "NEEDS_CHOICE: 用哪种？\nCHOICE: 甲\nCHOICE: 乙"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        current = store.get(task.id)
        assert current.status is TaskStatus.NEEDS_CHOICE
        assert current.choice_options == ["甲", "乙"]

    async def test_choosing_resumes_with_the_option_text(
        self, executor, store, fake_claude, workdir
    ):
        fake_claude.result = "NEEDS_CHOICE: 用哪种？\nCHOICE: 甲\nCHOICE: 乙"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        fake_claude.result = "干完了"
        await executor.choose(task.id, 2)
        await executor.wait_idle()

        assert "乙" in fake_claude.last_instruction

    async def test_choosing_returns_before_the_work_finishes(
        self, executor, store, fake_claude, workdir
    ):
        """按数字键之后必须立刻有回应，不能等 claude 跑完——client 只有 30 秒超时。"""
        fake_claude.result = "NEEDS_CHOICE: 用哪种？\nCHOICE: 甲\nCHOICE: 乙"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        fake_claude.result = "干完了"
        returned = await executor.choose(task.id, 1)
        assert returned.status is TaskStatus.RUNNING
        await executor.wait_idle()
        assert store.get(task.id).status is TaskStatus.DONE

    async def test_choosing_out_of_range_raises(
        self, executor, store, fake_claude, workdir
    ):
        fake_claude.result = "NEEDS_CHOICE: 用哪种？\nCHOICE: 甲\nCHOICE: 乙"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        with pytest.raises(ValueError):
            await executor.choose(task.id, 5)

    async def test_choosing_a_task_that_is_not_waiting_raises(
        self, executor, store, fake_claude, workdir
    ):
        fake_claude.result = "干完了"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        with pytest.raises(ValueError):
            await executor.choose(task.id, 1)


class TestDecisionRounds:
    async def test_a_task_cannot_ask_forever(
        self, executor, store, fake_claude, workdir
    ):
        """每一轮都是一次完整 claude 调用加一通电话。没有上限就是电话轰炸。"""
        fake_claude.result = "NEEDS_CHOICE: 又来？\nCHOICE: 甲\nCHOICE: 乙"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()

        for _ in range(MAX_DECISION_ROUNDS + 2):
            current = store.get(task.id)
            if current.status is not TaskStatus.NEEDS_CHOICE:
                break
            await executor.choose(task.id, 1)
            await executor.wait_idle()

        assert store.get(task.id).status is TaskStatus.FAILED

    async def test_plan_rounds_count_toward_the_same_limit(
        self, executor, store, fake_claude, workdir
    ):
        """plan 和 choice 共用一个计数器：一个想不明白的任务不能靠换着花样问就绕开上限。"""
        executor.plan_mode.set(True)
        fake_claude.result = "计划\nPLAN_SUMMARY: 摘要"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()
        assert store.get(task.id).decision_rounds == 1

        # 批准后续跑仍然抛出 NEEDS_CHOICE，凑够 MAX_DECISION_ROUNDS + 1 轮
        fake_claude.result = "NEEDS_CHOICE: 还要问？\nCHOICE: 甲\nCHOICE: 乙"
        for _ in range(MAX_DECISION_ROUNDS + 2):
            current = store.get(task.id)
            if current.status is TaskStatus.NEEDS_PLAN:
                await executor.approve(task.id)
            elif current.status is TaskStatus.NEEDS_CHOICE:
                await executor.choose(task.id, 1)
            else:
                break
            await executor.wait_idle()

        assert store.get(task.id).status is TaskStatus.FAILED

    async def test_confirm_rounds_count_toward_the_same_limit(
        self, executor, store, fake_claude, workdir
    ):
        """confirm 的每一轮也要计入 decision_rounds，不能独立于总预算之外
        （即便这个纯 confirm 场景里，更具体的 approval_rounds 先一步判定
        失败——两套机制并存不冲突，混合场景见下一条测试）。
        """
        fake_claude.result = f"{CONFIRM_MARKER} 需要清理"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()
        assert store.get(task.id).decision_rounds == 1

        for _ in range(MAX_DECISION_ROUNDS + 2):
            current = store.get(task.id)
            if current.status is not TaskStatus.NEEDS_CONFIRM:
                break
            await executor.approve(task.id)
            await executor.wait_idle()

        final = store.get(task.id)
        assert final.status is TaskStatus.FAILED
        # 纯 confirm 场景下 approval_rounds（上限 2）比 decision_rounds
        # （上限 3）更早触发——这本身没问题，两套机制都在正常工作，只是
        # 这条路径恰好是更具体的 approval_rounds 先判的。decision_rounds
        # 仍然被如实记到了 3（没有超过 3，但也没有被绕过或漏记）。
        assert final.decision_rounds == 3

    async def test_mixed_confirm_plan_choice_fail_at_the_fourth_decision(
        self, executor, store, fake_claude, workdir
    ):
        """三种停顿混合累计到第 4 次决策就该失败，不管类型怎么换着来。

        用户拍板的语义：一个任务全生命周期最多停下来问 3 次，不管什么类型；
        再想问就直接失败并回拨告知。
        """
        executor.plan_mode.set(True)
        fake_claude.result = "计划\nPLAN_SUMMARY: 摘要"
        task = store.create("干活", workdir, "1000")
        await executor.run_once()
        await executor.wait_idle()
        assert store.get(task.id).status is TaskStatus.NEEDS_PLAN
        assert store.get(task.id).decision_rounds == 1

        fake_claude.result = "NEEDS_CHOICE: 换个方式？\nCHOICE: 甲\nCHOICE: 乙"
        await executor.approve(task.id)  # 批准计划
        await executor.wait_idle()
        assert store.get(task.id).status is TaskStatus.NEEDS_CHOICE
        assert store.get(task.id).decision_rounds == 2

        fake_claude.result = f"{CONFIRM_MARKER} 需要清理构建产物"
        await executor.choose(task.id, 1)
        await executor.wait_idle()
        assert store.get(task.id).status is TaskStatus.NEEDS_CONFIRM
        assert store.get(task.id).decision_rounds == 3

        # 第 4 次停顿——不管类型是什么，累计到第 4 次就该失败
        await executor.approve(task.id)
        await executor.wait_idle()
        final = store.get(task.id)
        assert final.status is TaskStatus.FAILED
        assert final.decision_rounds == 4
