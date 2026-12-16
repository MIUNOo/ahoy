# SPDX-License-Identifier: AGPL-3.0-only
"""Agent SDK 执行器测试。

M2 之前这个文件测的是 ``StreamJsonParser``——增量解析 ``claude -p`` 的
stream-json 事件流。那一整层没了（SDK 直接给对象），所以这里测的换成了新
链路上真正会出错的三处：

1. **``can_use_tool`` 桥接**——把 SDK 的结构化请求翻成 ToolRequest、把用户的
   Decision 翻回 PermissionResult。翻错了就是"按钮没到达"，也就是 M2 要修的
   那个 bug 本身。
2. **``PreToolUse`` hook**——目录白名单和红线。它是唯一躲不过去的一层。
3. **可读描述**——那句话会被念给电话那头的人听，他要靠它决定按 1 还是按 2。

真正起 SDK 进程的部分不在单测里跑（那要一个登录过的 claude 和几十秒），
由端到端验证覆盖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk.types import (
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionRuleValue,
    PermissionUpdate,
)

from task_server.policy import ExecutionPolicy, find_red_lines, path_allowed
from task_server.runner import (
    ASK_TOOL,
    MAX_CHOICE_OPTIONS,
    PLAN_TOOL,
    ClaudeNotFound,
    Decision,
    ToolRequest,
    _PermissionBridge,
    _truncate,
    build_path_guard,
    describe_request,
    resolve_cli_path,
)


@dataclass
class FakeContext:
    """顶替 SDK 的 ToolPermissionContext。

    字段照 spike 实测的样子来：``title`` 恒为 None，``display_name`` 就是工具名，
    ``description`` 只有 Bash / Edit 有。
    """

    tool_use_id: str | None = "toolu_1"
    title: str | None = None
    display_name: str | None = None
    description: str | None = None
    suggestions: list[Any] = field(default_factory=list)


class _Recorder:
    """按脚本回答的 decide。"""

    def __init__(self, *decisions: Decision) -> None:
        self._queue = list(decisions)
        self.requests: list[ToolRequest] = []

    async def __call__(self, request: ToolRequest) -> Decision:
        self.requests.append(request)
        return self._queue.pop(0) if self._queue else Decision(allow=True)


class TestDescribeRequest:
    def test_bash_says_the_actual_command(self):
        text = describe_request("Bash", {"command": "curl https://example.com"})
        # 「跑一条命令」等于什么都没说，用户得听见是哪条命令才能判断
        assert "curl https://example.com" in text

    def test_webfetch_says_the_url(self):
        assert "example.com" in describe_request("WebFetch", {"url": "https://example.com"})

    def test_write_says_the_file(self):
        assert "a.py" in describe_request("Write", {"file_path": "/tmp/a.py"})

    def test_exit_plan_mode(self):
        assert describe_request(PLAN_TOOL, {"plan": "..."}) == "执行刚才那份计划"

    def test_falls_back_to_the_sdk_description(self):
        text = describe_request("SomeTool", {}, "does a thing")
        assert "SomeTool" in text and "does a thing" in text

    def test_bare_fallback(self):
        assert describe_request("SomeTool", {}) == "使用 SomeTool"


class TestPermissionBridge:
    async def test_allow_passes_the_input_through(self):
        decide = _Recorder(Decision(allow=True))
        bridge = _PermissionBridge(decide, None)
        payload = {"command": "curl https://example.com"}
        result = await bridge("Bash", payload, FakeContext())

        assert isinstance(result, PermissionResultAllow)
        assert result.updated_input == payload
        assert result.updated_permissions is None
        # tool_use_id 直接来自 SDK，中间没有任何推断步骤
        assert decide.requests[0].tool_use_id == "toolu_1"
        assert decide.requests[0].kind == "confirm"

    async def test_deny_carries_the_reason_to_the_model(self):
        decide = _Recorder(Decision(allow=False, message="用户拒绝了"))
        bridge = _PermissionBridge(decide, None)
        result = await bridge("Bash", {"command": "rm -rf /"}, FakeContext())

        assert isinstance(result, PermissionResultDeny)
        assert result.message == "用户拒绝了"
        assert result.interrupt is False

    async def test_deny_can_interrupt(self):
        decide = _Recorder(Decision(allow=False, message="用户未响应", interrupt=True))
        bridge = _PermissionBridge(decide, None)
        result = await bridge("Bash", {"command": "ls"}, FakeContext())
        assert result.interrupt is True

    async def test_remember_rewrites_the_suggestion_to_session_scope(self):
        """「本会话总是允许」不该顺手改掉这个仓库的 settings.local.json。"""
        suggestion = PermissionUpdate(
            type="addRules",
            rules=[PermissionRuleValue(tool_name="Bash", rule_content="curl *")],
            behavior="allow",
            destination="localSettings",
        )
        decide = _Recorder(Decision(allow=True, remember=True))
        bridge = _PermissionBridge(decide, None)
        result = await bridge(
            "Bash", {"command": "curl x"}, FakeContext(suggestions=[suggestion])
        )
        assert [u.destination for u in result.updated_permissions] == ["session"]

    async def test_plan_mode_is_recognised(self):
        decide = _Recorder(Decision(allow=True))
        bridge = _PermissionBridge(decide, None)
        await bridge(PLAN_TOOL, {"plan": "计划全文"}, FakeContext())
        request = decide.requests[0]
        assert request.kind == "plan"
        assert request.plan_text == "计划全文"

    async def test_plan_approval_switches_the_mode_back(self):
        """批完计划要把权限模式切回 default，否则后面每次改文件还得再按一次。"""
        switched = []

        class FakeClient:
            async def set_permission_mode(self, mode):
                switched.append(mode)

        bridge = _PermissionBridge(_Recorder(Decision(allow=True)), None)
        bridge.client = FakeClient()
        await bridge(PLAN_TOOL, {"plan": "x"}, FakeContext())
        assert switched == ["default"]

    async def test_plan_denial_does_not_switch_the_mode(self):
        switched = []

        class FakeClient:
            async def set_permission_mode(self, mode):
                switched.append(mode)

        bridge = _PermissionBridge(_Recorder(Decision(allow=False, message="不干")), None)
        bridge.client = FakeClient()
        await bridge(PLAN_TOOL, {"plan": "x"}, FakeContext())
        assert switched == []

    async def test_events_are_emitted_around_the_wait(self):
        seen = []
        bridge = _PermissionBridge(
            _Recorder(Decision(allow=True)), lambda k, p: seen.append((k, p))
        )
        await bridge("Bash", {"command": "ls"}, FakeContext())
        assert [k for k, _ in seen] == ["permission_request", "permission_decision"]

    async def test_waiting_time_is_accounted_separately(self):
        """等人的时间不能算进任务超时——那是在等人，不是在跑。"""
        import asyncio

        async def slow(request):
            await asyncio.sleep(0.05)
            return Decision(allow=True)

        bridge = _PermissionBridge(slow, None)
        await bridge("Bash", {"command": "ls"}, FakeContext())
        # 不卡 0.05：Windows 上 time.monotonic 一格约 15.6 毫秒，睡 0.05 秒量出来可以是 0.047（CI 上见过）。
        # 要验的是「等的这段时间记上了」，不是时钟有多准。
        assert bridge.waited_seconds >= 0.03


class TestAskUserQuestion:
    """spike 实测的回填格式：updated_input = {questions: 原样, answers: {问题: label}}。"""

    QUESTIONS = {
        "questions": [
            {
                "question": "用哪种语言？",
                "header": "语言",
                "options": [
                    {"label": "Python", "description": "..."},
                    {"label": "Go", "description": "..."},
                ],
                "multiSelect": False,
            }
        ]
    }

    async def test_answer_is_filled_back(self):
        decide = _Recorder(Decision(allow=True, answer="Go"))
        bridge = _PermissionBridge(decide, None)
        result = await bridge(ASK_TOOL, self.QUESTIONS, FakeContext())

        assert isinstance(result, PermissionResultAllow)
        assert result.updated_input["questions"] == self.QUESTIONS["questions"]
        assert result.updated_input["answers"] == {"用哪种语言？": "Go"}
        assert decide.requests[0].kind == "choice"
        assert decide.requests[0].options == ("Python", "Go")

    async def test_multiple_questions_are_asked_one_by_one(self):
        """一次 AskUserQuestion 可能问好几个问题，电话上一次只能报一个。"""
        payload = {
            "questions": [
                {
                    "question": "语言？",
                    "options": [{"label": "Python"}, {"label": "Go"}],
                },
                {
                    "question": "要测试吗？",
                    "options": [{"label": "要"}, {"label": "不要"}],
                },
            ]
        }
        decide = _Recorder(
            Decision(allow=True, answer="Python"), Decision(allow=True, answer="要")
        )
        bridge = _PermissionBridge(decide, None)
        result = await bridge(ASK_TOOL, payload, FakeContext())

        assert len(decide.requests) == 2
        assert result.updated_input["answers"] == {"语言？": "Python", "要测试吗？": "要"}

    async def test_options_beyond_the_keypad_limit_are_reported(self):
        payload = {
            "questions": [
                {
                    "question": "选一个",
                    "options": [{"label": f"选项{i}"} for i in range(6)],
                }
            ]
        }
        decide = _Recorder(Decision(allow=True, answer="选项0"))
        bridge = _PermissionBridge(decide, None)
        await bridge(ASK_TOOL, payload, FakeContext())
        request = decide.requests[0]
        assert len(request.options) == MAX_CHOICE_OPTIONS
        # 静默丢弃会让用户以为系统没听懂他的问题
        assert request.dropped == 2

    async def test_denial_stops_the_whole_call(self):
        decide = _Recorder(Decision(allow=False, message="没人可问"))
        bridge = _PermissionBridge(decide, None)
        result = await bridge(ASK_TOOL, self.QUESTIONS, FakeContext())
        assert isinstance(result, PermissionResultDeny)
        assert result.message == "没人可问"

    async def test_malformed_input_is_passed_through(self):
        """格式对不上就原样放行：这个工具本身没有副作用，卡住它没有收益。"""
        decide = _Recorder()
        bridge = _PermissionBridge(decide, None)
        result = await bridge(ASK_TOOL, {"questions": []}, FakeContext())
        assert isinstance(result, PermissionResultAllow)
        assert decide.requests == []


class TestPathGuard:
    @pytest.fixture
    def guard(self, tmp_path):
        allowed = tmp_path / "projects"
        allowed.mkdir()
        policy = ExecutionPolicy(workdir=allowed, allowed_dirs=(allowed,))
        return build_path_guard(policy), allowed

    async def test_inside_the_whitelist_passes(self, guard):
        hook, allowed = guard
        out = await hook(
            {"tool_name": "Write", "tool_input": {"file_path": str(allowed / "a.py")}},
            None,
            None,
        )
        # 空 dict = "我没意见"。返回 allow 会把 can_use_tool 整个跳过，
        # 那等于关掉了权限按钮。
        assert out == {}

    async def test_outside_is_denied(self, guard, tmp_path):
        hook, _ = guard
        out = await hook(
            {"tool_name": "Write", "tool_input": {"file_path": str(tmp_path / "x.py")}},
            None,
            None,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    async def test_dotdot_cannot_escape(self, guard, tmp_path):
        hook, allowed = guard
        out = await hook(
            {
                "tool_name": "Read",
                "tool_input": {"file_path": str(allowed / ".." / "secret.txt")},
            },
            None,
            None,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    async def test_bash_cwd_outside_is_denied(self, guard, tmp_path):
        hook, _ = guard
        out = await hook(
            {"tool_name": "Bash", "tool_input": {"command": "ls", "cwd": str(tmp_path)}},
            None,
            None,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    @pytest.mark.parametrize(
        "command",
        [
            "dd if=/dev/zero of=/dev/disk0",
            "sudo shutdown -h now",
            "cd x && npm publish",
            "cat x > /dev/sda",
        ],
    )
    async def test_red_lines_are_denied_even_in_the_whitelist(self, guard, command):
        """红线 hook 认的是命令文本任意位置，`sudo` 前缀和 `&&` 都躲不掉。"""
        hook, allowed = guard
        out = await hook(
            {"tool_name": "Bash", "tool_input": {"command": command, "cwd": str(allowed)}},
            None,
            None,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    @pytest.mark.parametrize("command", ["rm -rf build", "git push origin main", "curl https://x"])
    async def test_grey_zone_commands_reach_the_button(self, guard, command):
        """删文件、push、联网都不是红线——它们该弹一次按钮，用户批了就干。"""
        hook, allowed = guard
        out = await hook(
            {"tool_name": "Bash", "tool_input": {"command": command, "cwd": str(allowed)}},
            None,
            None,
        )
        assert out == {}


class TestRedLinePatterns:
    def test_finds_all_categories(self):
        assert find_red_lines("dd if=/dev/zero of=/dev/disk0") == ["磁盘级操作"]
        assert find_red_lines("reboot") == ["关机或重启"]
        assert find_red_lines("poetry publish") == ["发布软件包"]

    def test_ordinary_commands_are_clean(self):
        assert find_red_lines("pytest -q") == []
        assert find_red_lines("git status") == []
        # "add"、"address" 这类词里带 dd，不能误伤
        assert find_red_lines("git add .") == []


class TestPathAllowed:
    def test_nonexistent_target_still_checks_out(self, tmp_path):
        """Write 的目标文件通常还不存在，strict resolve 会直接抛。"""
        assert path_allowed(tmp_path / "not-yet" / "a.py", [tmp_path]) is True

    def test_claude_plans_dir_is_an_exception(self, tmp_path):
        """plan 模式实测会往 ~/.claude/plans/ 写草稿，拦掉它 plan 就跑不动。"""
        target = Path.home() / ".claude" / "plans" / "x.md"
        assert path_allowed(target, [tmp_path]) is True


class TestTruncate:
    def test_short_text_untouched(self):
        assert _truncate("abc") == ("abc", False)

    def test_long_text_is_marked(self):
        text, truncated = _truncate("x" * 9000)
        assert truncated is True
        assert text.endswith("（已截断）")


class TestResolveCliPath:
    def test_empty_is_not_resolved_here(self):
        # 空 = 不解析（只有测试这么调）；执行器交下来的从不为空。
        assert resolve_cli_path("") is None
        assert resolve_cli_path(None) is None

    def test_missing_absolute_path_raises(self):
        # 静默换成别处的会让"我明明指定了另一个 CLI"变成一个查不出来的谜
        with pytest.raises(ClaudeNotFound):
            resolve_cli_path("/nope/claude")

    def test_missing_on_path_raises(self):
        with pytest.raises(ClaudeNotFound):
            resolve_cli_path("definitely-not-a-real-binary-xyz")

    def test_existing_absolute_path_is_kept(self, tmp_path):
        fake = tmp_path / "claude"
        fake.write_text("#!/bin/sh\n")
        assert resolve_cli_path(str(fake)) == str(fake)


class TestUrlHostsAreSpokenSeparately:
    """播报稿会过 to_speech，那里的 URL 规则会把整段链接压成"一个链接"。

    念摘要时这是对的，用在权限确认上就毁了这句话的全部价值——用户听到的是
    "要访问一个链接，批准吗"，没法判断。所以域名要不带协议头再说一遍。
    """

    def test_bash_with_a_url_names_the_host(self):
        from task_server.summarize import to_speech

        text = describe_request("Bash", {"command": "curl -sS -i https://example.com"})
        assert "example.com" in to_speech(text)

    def test_webfetch_names_the_host(self):
        from task_server.summarize import to_speech

        text = describe_request("WebFetch", {"url": "https://example.com/a/b?q=1"})
        assert "example.com" in to_speech(text)

    def test_no_url_no_extra_clause(self):
        assert describe_request("Bash", {"command": "rm -rf build"}) == "执行命令 rm -rf build"

    def test_several_hosts_are_all_named(self):
        text = describe_request(
            "Bash", {"command": "curl https://a.example.com && curl https://b.example.com"}
        )
        assert "a.example.com" in text and "b.example.com" in text


class TestRunTaskModel:
    """``task_model`` 到 ``ClaudeAgentOptions.model`` 这一步不真的起 SDK 进程——

    把 ``ClaudeSDKClient`` 换成一个记下 ``options`` 就立刻抛异常的假货，
    ``run_task`` 的 ``except Exception`` 会接住，返回失败但不影响我们检查
    ``options.model`` 到底是什么。真正"model 能盖过 resume 会话原本的模型"
    这件事是 CLI 层的行为（``--model`` 帮助文本 + 官方文档已确认），不在这
    个单测的职责里。
    """

    @staticmethod
    def _policy(tmp_path) -> ExecutionPolicy:
        return ExecutionPolicy(workdir=tmp_path, allowed_dirs=(tmp_path,))

    @staticmethod
    async def _decide(request) -> Decision:
        return Decision(allow=True)

    @staticmethod
    def _capture_options(monkeypatch):
        import claude_agent_sdk

        captured: dict[str, Any] = {}

        class _StopEarly(Exception):
            pass

        class _FakeClient:
            def __init__(self, options):
                captured["options"] = options
                raise _StopEarly("stop before touching the network")

        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", _FakeClient)
        return captured

    async def test_empty_string_means_no_model_override(self, tmp_path, monkeypatch):
        from task_server.runner import run_task

        captured = self._capture_options(monkeypatch)
        result = await run_task(
            "测试指令",
            self._policy(tmp_path),
            decide=self._decide,
            task_model="",
        )
        assert result.ok is False
        # 留空就不该带 --model，交给 CLI 默认值 / 被 resume 会话原本的模型。
        assert captured["options"].model is None

    async def test_nonempty_model_is_passed_through(self, tmp_path, monkeypatch):
        from task_server.runner import run_task

        captured = self._capture_options(monkeypatch)
        result = await run_task(
            "测试指令",
            self._policy(tmp_path),
            decide=self._decide,
            task_model="opus",
        )
        assert result.ok is False
        assert captured["options"].model == "opus"

    async def test_none_means_no_model_override(self, tmp_path, monkeypatch):
        """不传 task_model（老调用方式）也不该意外带上 --model。"""
        from task_server.runner import run_task

        captured = self._capture_options(monkeypatch)
        await run_task(
            "测试指令",
            self._policy(tmp_path),
            decide=self._decide,
        )
        assert captured["options"].model is None

    async def test_claude_path_has_no_env(self, tmp_path, monkeypatch):
        """多接口（2026-11-05）：Claude 本机登录那条路的 options 不多一个字段。"""
        from task_server.runner import run_task

        captured = self._capture_options(monkeypatch)
        await run_task("测试指令", self._policy(tmp_path), decide=self._decide, task_model="opus")
        assert captured["options"].env == {}

    async def test_provider_env_reaches_the_options(self, tmp_path, monkeypatch):
        from task_server.runner import run_task

        captured = self._capture_options(monkeypatch)
        env = {"ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic", "ANTHROPIC_API_KEY": ""}
        await run_task(
            "测试指令", self._policy(tmp_path), decide=self._decide,
            task_model="deepseek-flash[1m]", env=env,
        )
        assert captured["options"].env == env
        assert captured["options"].model == "deepseek-flash[1m]"

    async def test_system_prompt_tells_the_agent_to_write_files_with_write_edit(
        self, tmp_path, monkeypatch
    ):
        """追加系统提示里带着「写文件用 Write / Edit，别用 Bash 重定向」（2026-10-03）。"""
        from task_server.runner import run_task

        captured = self._capture_options(monkeypatch)
        await run_task("测试指令", self._policy(tmp_path), decide=self._decide)
        prompt = captured["options"].system_prompt
        assert prompt["preset"] == "claude_code"
        assert "新建、修改、追加文件内容一律用 Write / Edit" in prompt["append"]


class TestRunTaskCancel:
    """用户按住说话打断（2026-09-28）：``cancel`` 置位 → ``client.interrupt()``，
    不硬杀进程；接着把收尾的 ResultMessage 收完，session_id 留得住，下一条指令
    才能 resume 同一段对话。"""

    @staticmethod
    def _policy(tmp_path) -> ExecutionPolicy:
        return ExecutionPolicy(workdir=tmp_path, allowed_dirs=(tmp_path,))

    @staticmethod
    async def _decide(request) -> Decision:
        return Decision(allow=True)

    @staticmethod
    def _fake_client(monkeypatch, *, answer_interrupt: bool = True):
        import asyncio

        import claude_agent_sdk
        from claude_agent_sdk.types import ResultMessage, SystemMessage

        seen: dict[str, Any] = {"interrupts": 0, "queries": [], "disconnected": False}

        class _FakeClient:
            def __init__(self, options):
                self._stopped = asyncio.Event()

            async def connect(self):
                pass

            async def query(self, text):
                seen["queries"].append(text)

            async def interrupt(self):
                seen["interrupts"] += 1
                if answer_interrupt:
                    self._stopped.set()

            async def disconnect(self):
                seen["disconnected"] = True

            async def receive_response(self):
                yield SystemMessage(subtype="init", data={"session_id": "sess-init"})
                # 模型在干活，直到被打断
                await self._stopped.wait()
                yield ResultMessage(
                    subtype="error_during_execution",
                    duration_ms=10,
                    duration_api_ms=5,
                    is_error=True,
                    num_turns=1,
                    session_id="sess-final",
                    terminal_reason="aborted_streaming",
                )

        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", _FakeClient)
        return seen

    async def test_cancel_interrupts_and_keeps_the_session(self, tmp_path, monkeypatch):
        import asyncio

        from task_server.runner import run_task

        seen = self._fake_client(monkeypatch)
        cancel = asyncio.Event()
        run = asyncio.create_task(
            run_task("写个脚本", self._policy(tmp_path), decide=self._decide, cancel=cancel)
        )
        await asyncio.sleep(0.05)
        assert not run.done(), "没打断之前模型一直在干活"
        cancel.set()
        result = await asyncio.wait_for(run, 2)
        assert seen["interrupts"] == 1
        assert result.interrupted is True
        assert result.timed_out is False
        # 收尾那条 ResultMessage 收到了：用它的 session_id
        assert result.session_id == "sess-final"
        assert seen["disconnected"] is True

    async def test_cancel_without_a_closing_message_still_keeps_the_init_session(
        self, tmp_path, monkeypatch
    ):
        import asyncio

        from task_server import runner
        from task_server.runner import run_task

        monkeypatch.setattr(runner, "CANCEL_GRACE_SECONDS", 0.05)
        self._fake_client(monkeypatch, answer_interrupt=False)
        cancel = asyncio.Event()
        cancel.set()
        result = await asyncio.wait_for(
            run_task("写个脚本", self._policy(tmp_path), decide=self._decide, cancel=cancel), 2
        )
        assert result.interrupted is True
        assert result.session_id == "sess-init"

    async def test_preface_reaches_the_model_but_not_the_transcript(self, tmp_path, monkeypatch):
        import asyncio

        from task_server.runner import run_task

        seen = self._fake_client(monkeypatch)
        events: list[tuple[str, dict]] = []
        cancel = asyncio.Event()
        cancel.set()
        await run_task(
            "接着做",
            self._policy(tmp_path),
            decide=self._decide,
            cancel=cancel,
            preface="上一条被打断了。",
            on_event=lambda kind, payload: events.append((kind, payload)),
        )
        assert seen["queries"] == ["上一条被打断了。\n\n接着做"]
        assert ("user_instruction", {"text": "接着做"}) in events
