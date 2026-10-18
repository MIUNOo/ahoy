# SPDX-License-Identifier: AGPL-3.0-only
"""PlanMode 与 AutoMode 的互斥关系。"""

from __future__ import annotations

from structlog.testing import capture_logs

from task_server.runtime_state import AutoMode, PlanMode, build_switches


class TestMutualExclusion:
    """plan 和 auto 是互斥的：一个说"先给我计划再动手"，另一个说"别问我直接干"。

    用户选的就是互斥，理由是不必再去想"两个同时开着到底会怎样"。
    """

    def _pair(self, tmp_path):
        auto = AutoMode(tmp_path / "auto.txt")
        plan = PlanMode(tmp_path / "plan.txt")
        auto.excludes(plan)
        plan.excludes(auto)
        return auto, plan

    def test_turning_on_plan_turns_off_auto(self, tmp_path):
        auto, plan = self._pair(tmp_path)
        auto.set(True)
        plan.set(True)
        assert plan.enabled
        assert not auto.enabled

    def test_turning_on_auto_turns_off_plan(self, tmp_path):
        auto, plan = self._pair(tmp_path)
        plan.set(True)
        auto.set(True)
        assert auto.enabled
        assert not plan.enabled

    def test_turning_one_off_leaves_the_other_alone(self, tmp_path):
        auto, plan = self._pair(tmp_path)
        plan.set(True)
        plan.set(False)
        assert not auto.enabled, "关掉 plan 不该顺手打开 auto"

    def test_plan_survives_a_restart(self, tmp_path):
        PlanMode(tmp_path / "plan.txt").set(True)
        assert PlanMode(tmp_path / "plan.txt").enabled

    def test_peer_state_is_persisted_too(self, tmp_path):
        """互斥必须落盘，否则重启后会冒出两个都开着的状态。"""
        auto, plan = self._pair(tmp_path)
        auto.set(True)
        plan.set(True)
        assert not AutoMode(tmp_path / "auto.txt").enabled


class TestRestoreWarningWording:
    """AutoMode 的告警文案是线上已经在用的字符串，抽基类时绝不能被
    f-string 拼标签悄悄带偏 —— 那样运维按老文案 grep 日志会突然搜不到。
    这条约束之前只活在人的记忆里，这里补一条测试守着。
    """

    def test_auto_mode_restore_warning_has_no_switch_word(self, tmp_path):
        state_file = tmp_path / "auto.txt"
        state_file.write_text("on", encoding="utf-8")

        with capture_logs() as logs:
            AutoMode(state_file)

        warnings = [e for e in logs if e["log_level"] == "warning"]
        assert warnings, "从「上次开着」的状态文件加载应该记一条告警"
        assert "开关" not in warnings[0]["event"], "文案被基类拼接带偏了"
        assert warnings[0]["event"] == "自动批准仍处于打开状态（上次没关）"


class TestSwitchFactory:
    """Task 1 只造了开关和 excludes()，没有任何生产代码调用它——互斥只在
    单测里成立，电话上完全不生效。这里守住生产接线入口本身。
    """

    def test_the_factory_wires_exclusion_both_ways(self, tmp_path):
        """漏了接线的话互斥只在单测里成立，电话上完全不生效。"""
        auto, plan = build_switches(tmp_path)
        plan.set(True)
        assert not auto.enabled
        auto.set(True)
        assert not plan.enabled

    def test_the_factory_uses_the_expected_file_names(self, tmp_path):
        auto, plan = build_switches(tmp_path)
        auto.set(True)
        plan.set(True)
        assert (tmp_path / "auto_mode.txt").exists()
        assert (tmp_path / "plan_mode.txt").exists()
