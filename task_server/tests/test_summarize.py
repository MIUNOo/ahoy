# SPDX-License-Identifier: AGPL-3.0-only
"""播报稿生成测试。判据只有一条：念出来是不是人话。"""

from __future__ import annotations

import pytest

from task_server.summarize import (
    CODE_PLACEHOLDER,
    DEFAULT_MAX_CHARS,
    REPLY_CONTINUES,
    REPLY_SPEECH_MAX_CHARS,
    TABLE_PLACEHOLDER,
    build_announcement,
    describe_changes,
    reply_to_speech,
    to_speech,
)

# Kimi 真机上那种回复（2026-11-08）：远超两三句，标题、加粗、列表、表格、代码块、表情全上。
KIMI_REPLY = """## 修改总结

我已经完成了 **登录超时** 的修复，主要改动如下：

### 1. 后端
- 在 `auth/session.py` 里把超时从 30 秒改成 120 秒
- 新增了 [重试逻辑](https://example.com/docs/retry)，失败时最多重试三次
- [x] 单元测试已经补上

### 2. 前端
1. 登录页加了加载提示
2. 超时后会弹出友好的错误信息 ✅

| 文件 | 改动 | 行数 |
|------|------|------|
| session.py | 超时 | +12 |
| login.tsx | 提示 | +30 |

```python
TIMEOUT = 120
RETRIES = 3
```

---

> 注意：需要重启服务才能生效。

如果还有其他问题，随时告诉我！"""



class TestToSpeech:
    def test_plain_text_passes_through(self):
        assert to_speech("已经补全了部署章节。") == "已经补全了部署章节。"

    def test_empty_input(self):
        assert to_speech("") == ""
        assert to_speech("   \n  ") == ""

    def test_strips_code_blocks(self):
        text = "改好了。\n```python\ndef f():\n    return 1\n```\n可以用了。"
        spoken = to_speech(text)
        assert "def f" not in spoken
        assert "改好了" in spoken
        assert "可以用了" in spoken

    def test_unwraps_inline_code(self):
        assert to_speech("修改了 `main.py` 里的逻辑") == "修改了 main.py 里的逻辑"

    def test_strips_markdown_headings_and_lists(self):
        spoken = to_speech("## 结果\n- 第一项\n- 第二项")
        assert "#" not in spoken
        assert "第一项" in spoken and "第二项" in spoken
        assert not spoken.startswith("-")

    def test_strips_emphasis_markers(self):
        assert to_speech("这是 **重点** 内容") == "这是 重点 内容"

    def test_underscores_in_identifiers_survive(self):
        """标识符里的下划线不能被当成 Markdown 斜体吃掉。

        实测踩过：「voice_gateway 的 src 目录…都在 voice_gateway 包里」被
        按 `_..._` 匹配成斜体，念出来变成「voicegateway」。
        """
        text = "voice_gateway 的 src 目录下有 15 个文件，都在 voice_gateway 包里。"
        assert to_speech(text) == text

    def test_dunder_names_survive(self):
        assert "__init__" in to_speech("改了 __init__ 和 __main__ 两个文件")

    def test_snake_case_pair_is_not_italicised(self):
        spoken = to_speech("task_server 调用了 voice_gateway")
        assert "task_server" in spoken
        assert "voice_gateway" in spoken

    def test_link_keeps_the_label_not_the_url(self):
        assert to_speech("见 [部署文档](https://example.com/a/b)") == "见 部署文档"

    def test_bare_url_becomes_a_phrase(self):
        spoken = to_speech("详见 https://example.com/very/long/path")
        assert "http" not in spoken
        assert "一个链接" in spoken

    def test_long_path_reduced_to_filename(self):
        spoken = to_speech("更新了 F:/git_project/Speech2agent/README.md 文件")
        assert "git_project" not in spoken
        assert "README.md" in spoken

    def test_unix_path_reduced_too(self):
        spoken = to_speech("写入 /var/log/asterisk/messages.log 完成")
        assert "/var/log" not in spoken
        assert "messages.log" in spoken

    def test_short_slash_words_are_not_mangled(self):
        # 只有两级以上的路径才当路径，避免误伤普通文本
        assert to_speech("读/写权限已调整") == "读/写权限已调整"

    def test_collapses_whitespace(self):
        assert to_speech("第一句。\n\n\n  第二句。") == "第一句。 第二句。"

    def test_truncates_at_sentence_boundary(self):
        text = "已经补全了部署章节，新增了十八行说明。" + "另外还顺手整理了目录结构。" * 10
        spoken = to_speech(text, max_chars=40)
        assert len(spoken) <= 41
        assert spoken.endswith("。")
        assert "…" not in spoken

    def test_truncates_with_ellipsis_when_no_boundary(self):
        spoken = to_speech("啊" * 200, max_chars=50)
        assert spoken.endswith("…")
        assert len(spoken) <= 51

    def test_prefers_content_over_a_too_early_boundary(self):
        """句号出现得太早时宁可用省略号，也不要只念一句没信息量的短话。"""
        text = "好了。" + "接下来是真正有内容的部分" * 20
        spoken = to_speech(text, max_chars=60)
        assert spoken.endswith("…")
        assert "真正有内容" in spoken

    def test_short_text_is_not_truncated(self):
        text = "任务完成。"
        assert to_speech(text, max_chars=100) == text


class TestDescribeChanges:
    def test_no_changes(self):
        assert describe_changes([]) == ""

    def test_single_file(self):
        assert describe_changes(["F:/proj/README.md"]) == "改了 README.md"

    def test_a_few_files_are_all_named(self):
        assert describe_changes(["a/x.py", "b/y.py"]) == "改了 x.py、y.py"

    def test_many_files_are_summarized(self):
        files = [f"src/f{i}.py" for i in range(7)]
        spoken = describe_changes(files)
        assert "等 7 个文件" in spoken
        assert spoken.count("、") == 2  # 只点名前三个


class TestBuildAnnouncement:
    def test_success_uses_the_model_summary(self):
        spoken = build_announcement(
            instruction="补全 README",
            ok=True,
            result_text="已在部署章节新增 Tailscale 说明，共 18 行。",
        )
        assert spoken == "已在部署章节新增 Tailscale 说明，共 18 行。"

    def test_success_without_summary_falls_back_to_changed_files(self):
        spoken = build_announcement(
            instruction="补全 README",
            ok=True,
            result_text="",
            changed_files=["F:/proj/README.md"],
        )
        assert "任务完成" in spoken
        assert "README.md" in spoken

    def test_success_with_nothing_at_all_still_says_something(self):
        spoken = build_announcement(instruction="跑一下测试", ok=True)
        assert spoken
        assert "跑一下测试" in spoken

    def test_failure_states_the_reason(self):
        spoken = build_announcement(
            instruction="推送代码", ok=False, error="没有远端仓库配置"
        )
        assert "没能完成" in spoken
        assert "没有远端仓库配置" in spoken

    def test_failure_without_reason_is_still_speakable(self):
        spoken = build_announcement(instruction="x", ok=False)
        assert "没能完成" in spoken
        assert "没有更多信息" in spoken

    def test_confirmation_request_asks_a_question(self):
        spoken = build_announcement(
            instruction="清理构建产物",
            ok=False,
            pending_action="需要执行 rm -rf dist 删除旧的构建输出",
        )
        assert "确认" in spoken
        assert "rm -rf dist" in spoken
        assert spoken.endswith("？")

    def test_confirmation_takes_priority_over_failure(self):
        """待确认不是失败，话术不能说成「没能完成」。"""
        spoken = build_announcement(
            instruction="x",
            ok=False,
            error="被拒绝",
            pending_action="需要 git push",
        )
        assert "没能完成" not in spoken
        assert "git push" in spoken

    def test_announcement_is_markdown_free(self):
        spoken = build_announcement(
            instruction="x",
            ok=True,
            result_text="修好了 `bug`，见 [说明](https://x.com)。\n```\ncode\n```",
        )
        for marker in ("`", "[", "](", "```", "http"):
            assert marker not in spoken

    @pytest.mark.parametrize("max_chars", [50, 120, 300])
    def test_respects_length_budget(self, max_chars):
        # 成功的回复按 reply_max_chars 限长，超了要补一句「后面还有」（2026-11-08）。
        spoken = build_announcement(
            instruction="x", ok=True, result_text="很长的一句话。" * 50,
            reply_max_chars=max_chars,
        )
        assert len(spoken) <= max_chars + 1 + len(REPLY_CONTINUES)
        assert spoken.endswith(REPLY_CONTINUES)

    def test_long_kimi_reply_is_spoken_in_full(self):
        """复现（2026-11-08）：Kimi 的长回复以前被 180 字一刀切掉，紧接着就「汇报完毕」。"""
        spoken = build_announcement(instruction="修登录超时", ok=True, result_text=KIMI_REPLY)
        assert len(spoken) > DEFAULT_MAX_CHARS
        # 最后一句也念到了，没有被截断。
        assert "随时告诉我" in spoken
        assert "需要重启服务才能生效" in spoken
        assert REPLY_CONTINUES not in spoken
        assert "…" not in spoken


class TestReplyToSpeech:
    def test_markdown_becomes_plain_words(self):
        spoken = reply_to_speech(KIMI_REPLY)
        for marker in ("#", "**", "`", "](", "http", "|", "---", ">", "[x]", "✅", "TIMEOUT"):
            assert marker not in spoken, marker
        assert "登录超时" in spoken
        assert "一个链接" not in spoken  # 链接只念文字
        assert "重试逻辑" in spoken
        assert "session.py" in spoken

    def test_code_and_tables_become_a_phrase(self):
        spoken = reply_to_speech(KIMI_REPLY)
        assert spoken.count(CODE_PLACEHOLDER) == 1
        assert spoken.count(TABLE_PLACEHOLDER) == 1
        assert "login.tsx" not in spoken  # 表格里的格子不念

    def test_list_items_get_sentence_breaks(self):
        spoken = reply_to_speech("结果如下\n- 第一项\n- 第二项")
        assert spoken == "结果如下。 第一项。 第二项。"

    def test_unclosed_code_fence_is_swallowed(self):
        spoken = reply_to_speech("改好了。\n```python\nprint(1)\n")
        assert "print" not in spoken
        assert CODE_PLACEHOLDER in spoken

    def test_table_without_outer_pipes(self):
        spoken = reply_to_speech("看下表：\na | b\n---|---\n1 | 2\n完事。")
        assert TABLE_PLACEHOLDER in spoken
        assert "1 | 2" not in spoken
        assert "完事" in spoken

    def test_huge_reply_stops_at_a_sentence_and_says_so(self):
        text = "".join(f"第{i}件事已经办好了。" for i in range(300))
        spoken = reply_to_speech(text)
        assert spoken.endswith(REPLY_CONTINUES)
        body = spoken[: -len(REPLY_CONTINUES)].rstrip()
        assert body.endswith("。")
        assert len(body) <= REPLY_SPEECH_MAX_CHARS

    def test_huge_reply_without_full_stops_falls_back_to_commas(self):
        text = "，".join("这一段一直没有句号" for _ in range(200))
        spoken = reply_to_speech(text, max_chars=100)
        assert spoken.endswith(REPLY_CONTINUES)
        assert spoken[: -len(REPLY_CONTINUES)].rstrip().endswith("，")

    def test_short_claude_style_reply_unchanged(self):
        text = "已在部署章节新增 Tailscale 说明，共 18 行。"
        assert reply_to_speech(text) == text
