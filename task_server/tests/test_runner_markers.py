"""新标记的解析。

模型不总是守协议，所以每条异常路径都得有确定行为 —— 静默丢弃会让用户
以为它没听懂，而任务失败又太粗暴。
"""

from __future__ import annotations

from task_server.runner import (
    MAX_CHOICE_OPTIONS,
    extract_choice,
    extract_plan_summary,
    strip_markers,
)


class TestPlanSummary:
    def test_it_is_extracted(self):
        text = "详细计划……\nPLAN_SUMMARY: 要改三个文件，给 tts 加重连。"
        assert extract_plan_summary(text) == "要改三个文件，给 tts 加重连。"

    def test_missing_summary_returns_none(self):
        """缺了不能让任务失败，调用方会回退到 summarize。"""
        assert extract_plan_summary("就是一段普通计划正文") is None

    def test_empty_summary_returns_none(self):
        assert extract_plan_summary("PLAN_SUMMARY:   ") is None


class TestChoice:
    def test_question_and_options(self):
        text = "NEEDS_CHOICE: 用哪种方案？\nCHOICE: 直接改\nCHOICE: 新增函数"
        choice = extract_choice(text)
        assert choice.question == "用哪种方案？"
        assert choice.options == ("直接改", "新增函数")
        assert choice.dropped == 0

    def test_more_than_four_options_are_capped_and_counted(self):
        """超出的必须能被上报，播报里要明说 —— 静默丢弃会让用户以为它没听懂。"""
        lines = ["NEEDS_CHOICE: 选哪个？"] + [f"CHOICE: 选项{i}" for i in range(6)]
        choice = extract_choice("\n".join(lines))
        assert len(choice.options) == MAX_CHOICE_OPTIONS
        assert choice.dropped == 2

    def test_a_single_option_is_not_a_choice(self):
        """一个选项没得选。

        返回 None 之后调用方就当普通输出处理：正文照常念给用户听，只是不进
        needs_choice。规格里原本写的是"降级成是/否"，但那需要凭空造一个第二
        选项，反而更容易误导 —— 用户会以为那是 Claude 给的。
        """
        assert extract_choice("NEEDS_CHOICE: 行吗？\nCHOICE: 就这个") is None

    def test_no_options_is_not_a_choice(self):
        assert extract_choice("NEEDS_CHOICE: 行吗？") is None

    def test_no_marker_returns_none(self):
        assert extract_choice("普通输出") is None


class TestStripMarkers:
    def test_all_protocol_lines_are_removed(self):
        text = (
            "正文一\nNEEDS_CONFIRMATION: 要删文件\nPLAN_SUMMARY: 摘要\n"
            "NEEDS_CHOICE: 问题\nCHOICE: A\n正文二"
        )
        assert strip_markers(text) == "正文一\n正文二"

    def test_plain_text_is_untouched(self):
        assert strip_markers("正文一\n正文二") == "正文一\n正文二"
