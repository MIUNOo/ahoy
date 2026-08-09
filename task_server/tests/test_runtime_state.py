"""PlanMode 与 AutoMode 的互斥关系。"""

from __future__ import annotations

from task_server.runtime_state import AutoMode, PlanMode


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
