"""Claude Code headless 执行器测试。

用一个假的 claude 脚本喂出预设的 stream-json，从而在不真正调用模型的前提下
验证事件流解析、授权拦截、失败与超时处理。
"""

from __future__ import annotations

import json
import shutil
import sys
import textwrap

import pytest

from task_server import runner
from task_server.policy import CONFIRM_MARKER, ExecutionPolicy
from task_server.runner import (
    ClaudeNotFound,
    StreamJsonParser,
    extract_confirmation,
    resolve_claude_binary,
    run_task,
    strip_confirmation,
)


def _assistant_event(*tool_calls):
    return {
        "type": "assistant",
        "session_id": "sess-1",
        "message": {
            "content": [
                {"type": "tool_use", "name": name, "input": {"file_path": path}}
                for name, path in tool_calls
            ]
        },
    }


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """造一个假 claude：按给定的行逐条打到 stdout，然后以指定退出码结束。

    通过替换 build_claude_command 接管 argv 构造，这样测试不依赖真实的
    claude 可执行文件，也不需要在 PATH 里放东西。
    """

    def _install(lines: list[str], *, exit_code: int = 0, delay: float = 0.0):
        script = tmp_path / "fake_claude.py"
        script.write_text(
            textwrap.dedent(
                f"""
                import sys, time
                lines = {json.dumps(lines)}
                for line in lines:
                    print(line, flush=True)
                    time.sleep({delay})
                sys.exit({exit_code})
                """
            ),
            encoding="utf-8",
        )

        def fake_build(instruction, policy, **kwargs):
            return [sys.executable, str(script)]

        monkeypatch.setattr(runner, "build_claude_command", fake_build)
        monkeypatch.setattr(runner, "resolve_claude_binary", lambda b: b)

    return _install


@pytest.fixture
def policy(tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    return ExecutionPolicy(workdir=workdir)


class TestResolveClaudeBinary:
    def test_finds_binary_on_path(self):
        # Windows 上叫 python、POSIX 上叫 python3，挑一个真在 PATH 里的名字。
        # 早先写成 `resolve("python") or resolve("python3")`——or 接不住异常，
        # 在没有 `python` 的 macOS 上第一个调用就抛了。
        name = next(n for n in ("python3", "python") if shutil.which(n))
        assert resolve_claude_binary(name)

    def test_missing_binary_raises(self):
        with pytest.raises(ClaudeNotFound, match="PATH"):
            resolve_claude_binary("definitely-not-a-real-binary-xyz")

    def test_explicit_path_that_exists_is_returned(self, tmp_path):
        target = tmp_path / "claude.exe"
        target.write_text("", encoding="utf-8")
        assert resolve_claude_binary(str(target)) == str(target)

    def test_explicit_path_that_is_missing_raises(self, tmp_path):
        with pytest.raises(ClaudeNotFound, match="不存在"):
            resolve_claude_binary(str(tmp_path / "nope" / "claude"))


class TestStreamJsonParser:
    def test_captures_session_id(self):
        p = StreamJsonParser()
        p.feed_line(json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}))
        assert p.session_id == "abc"

    def test_collects_written_files_in_order(self):
        p = StreamJsonParser()
        p.feed_line(json.dumps(_assistant_event(("Edit", "a.py"), ("Write", "b.md"))))
        assert p.changed_files == ["a.py", "b.md"]

    def test_deduplicates_repeated_edits(self):
        p = StreamJsonParser()
        p.feed_line(json.dumps(_assistant_event(("Edit", "a.py"))))
        p.feed_line(json.dumps(_assistant_event(("Edit", "a.py"))))
        assert p.changed_files == ["a.py"]

    def test_ignores_read_only_tools(self):
        p = StreamJsonParser()
        p.feed_line(json.dumps(_assistant_event(("Read", "a.py"), ("Grep", "b.py"))))
        assert p.changed_files == []

    def test_captures_result_text(self):
        p = StreamJsonParser()
        p.feed_line(json.dumps({"type": "result", "result": "改好了", "is_error": False}))
        assert p.result_text == "改好了"
        assert p.is_error is False

    def test_flags_error_result(self):
        p = StreamJsonParser()
        p.feed_line(json.dumps({"type": "result", "result": "炸了", "is_error": True}))
        assert p.is_error is True
        assert p.error_message == "炸了"

    def test_skips_non_json_noise(self):
        p = StreamJsonParser()
        assert p.feed_line("Warning: something happened") is None
        assert p.feed_line("") is None
        assert p.session_id is None

    def test_skips_json_that_is_not_an_object(self):
        p = StreamJsonParser()
        assert p.feed_line("[1, 2, 3]") is None


class TestConfirmationExtraction:
    def test_extracts_request_text(self):
        text = f"我需要清理构建产物。\n{CONFIRM_MARKER} 需要执行 rm -rf dist 删除旧的构建输出"
        assert extract_confirmation(text) == "需要执行 rm -rf dist 删除旧的构建输出"

    def test_returns_none_when_absent(self):
        assert extract_confirmation("一切正常，已完成。") is None

    def test_marker_without_detail_still_blocks(self):
        assert extract_confirmation(CONFIRM_MARKER) is not None

    def test_strip_removes_only_the_marker_line(self):
        text = f"第一行\n{CONFIRM_MARKER} 要删东西\n第三行"
        assert strip_confirmation(text) == "第一行\n第三行"

    def test_strip_is_noop_without_marker(self):
        assert strip_confirmation("干净的输出") == "干净的输出"


class TestRunTask:
    async def test_successful_run(self, fake_claude, policy):
        fake_claude(
            [
                json.dumps({"type": "system", "subtype": "init", "session_id": "sess-9"}),
                json.dumps(_assistant_event(("Write", "README.md"))),
                json.dumps(
                    {"type": "result", "result": "已补全 README。", "is_error": False,
                     "session_id": "sess-9"}
                ),
            ]
        )
        result = await run_task("补全 README", policy)

        assert result.ok is True
        assert result.result_text == "已补全 README。"
        assert result.session_id == "sess-9"
        assert result.changed_files == ["README.md"]
        assert result.is_blocked is False
        assert result.error is None

    async def test_confirmation_request_blocks_the_task(self, fake_claude, policy):
        final = f"准备清理构建目录。\n{CONFIRM_MARKER} 需要执行 rm -rf dist"
        fake_claude(
            [
                json.dumps({"type": "system", "session_id": "sess-5"}),
                json.dumps({"type": "result", "result": final, "is_error": False}),
            ]
        )
        result = await run_task("清理构建产物", policy)

        assert result.ok is False
        assert result.is_blocked is True
        assert result.needs_confirmation == "需要执行 rm -rf dist"
        # 播报稿里不该带上这行协议标记
        assert CONFIRM_MARKER not in result.result_text
        assert result.result_text == "准备清理构建目录。"
        # session_id 必须留下，放行后要靠它续跑
        assert result.session_id == "sess-5"

    async def test_nonzero_exit_is_a_failure(self, fake_claude, policy):
        fake_claude([json.dumps({"type": "system", "session_id": "s"})], exit_code=2)
        result = await run_task("x", policy)
        assert result.ok is False
        assert result.error is not None
        assert result.is_blocked is False

    async def test_error_result_event_is_a_failure(self, fake_claude, policy):
        fake_claude(
            [json.dumps({"type": "result", "result": "模型报错", "is_error": True})]
        )
        result = await run_task("x", policy)
        assert result.ok is False
        assert result.error == "模型报错"

    async def test_timeout_kills_the_process(self, fake_claude, policy):
        fake_claude(
            [json.dumps({"type": "system", "session_id": "s"})] * 50,
            delay=0.5,
        )
        result = await run_task("很慢的活", policy, timeout=0.8)

        assert result.ok is False
        assert result.timed_out is True
        assert "中止" in (result.error or "")
        # 超时也要保留已知的 session_id，方便事后追查
        assert result.session_id == "s"

    async def test_events_are_forwarded_to_callback(self, fake_claude, policy):
        fake_claude(
            [
                json.dumps({"type": "system", "session_id": "s"}),
                json.dumps({"type": "result", "result": "好了", "is_error": False}),
            ]
        )
        seen: list[str] = []
        await run_task("x", policy, on_event=lambda e: seen.append(e.get("type", "")))
        assert seen == ["system", "result"]

    async def test_noise_lines_do_not_break_parsing(self, fake_claude, policy):
        fake_claude(
            [
                "Warning: 某个无关告警",
                json.dumps({"type": "result", "result": "完成", "is_error": False}),
                "另一行噪声",
            ]
        )
        result = await run_task("x", policy)
        assert result.ok is True
        assert result.result_text == "完成"
