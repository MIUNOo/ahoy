"""安全边界测试。这一层是电话线到 shell 之间唯一的闸门，覆盖要够狠。"""

from __future__ import annotations

import os

import pytest

from task_server.policy import (
    CONFIRM_MARKER,
    SAFE_TOOLS,
    ExecutionPolicy,
    PolicyViolation,
    build_claude_command,
    contains,
    find_dangerous,
    resolve_workdir,
)


@pytest.fixture
def sandbox(tmp_path):
    """一个允许的根目录，内含子目录；外加一个不允许的兄弟目录。"""
    allowed = tmp_path / "projects"
    (allowed / "demo" / "src").mkdir(parents=True)
    outside = tmp_path / "secrets"
    outside.mkdir()
    return allowed, outside


class TestContains:
    def test_self_is_contained(self, tmp_path):
        assert contains(tmp_path, tmp_path)

    def test_child_is_contained(self, tmp_path):
        child = tmp_path / "a" / "b"
        child.mkdir(parents=True)
        assert contains(tmp_path, child)

    def test_sibling_is_not_contained(self, tmp_path):
        (tmp_path / "app").mkdir()
        (tmp_path / "app-secrets").mkdir()
        # 关键：前缀相同但不是子目录，不能被字符串前缀匹配骗过去
        assert not contains(tmp_path / "app", tmp_path / "app-secrets")


class TestResolveWorkdir:
    def test_accepts_the_allowed_root(self, sandbox):
        allowed, _ = sandbox
        assert resolve_workdir(allowed, [allowed]) == allowed.resolve()

    def test_accepts_nested_subdirectory(self, sandbox):
        allowed, _ = sandbox
        target = allowed / "demo" / "src"
        assert resolve_workdir(target, [allowed]) == target.resolve()

    def test_rejects_directory_outside_whitelist(self, sandbox):
        allowed, outside = sandbox
        with pytest.raises(PolicyViolation, match="白名单"):
            resolve_workdir(outside, [allowed])

    def test_rejects_dotdot_escape(self, sandbox):
        allowed, outside = sandbox
        escape = allowed / "demo" / ".." / ".." / outside.name
        with pytest.raises(PolicyViolation, match="白名单"):
            resolve_workdir(escape, [allowed])

    def test_rejects_nonexistent_directory(self, sandbox):
        allowed, _ = sandbox
        with pytest.raises(PolicyViolation, match="不存在"):
            resolve_workdir(allowed / "nope", [allowed])

    def test_rejects_a_file(self, sandbox):
        allowed, _ = sandbox
        f = allowed / "demo" / "README.md"
        f.write_text("x", encoding="utf-8")
        with pytest.raises(PolicyViolation, match="不是一个目录"):
            resolve_workdir(f, [allowed])

    def test_empty_whitelist_denies_everything(self, sandbox):
        allowed, _ = sandbox
        with pytest.raises(PolicyViolation, match="未配置"):
            resolve_workdir(allowed, [])

    def test_nonexistent_whitelist_entry_is_skipped(self, sandbox):
        allowed, _ = sandbox
        bogus = allowed.parent / "does-not-exist"
        assert resolve_workdir(allowed, [bogus, allowed]) == allowed.resolve()

    @pytest.mark.skipif(os.name != "nt", reason="仅 Windows 的路径大小写不敏感")
    def test_case_insensitive_match_on_windows(self, sandbox):
        allowed, _ = sandbox
        upper = str(allowed / "DEMO")
        assert resolve_workdir(upper, [allowed]) == (allowed / "demo").resolve()

    @pytest.mark.skipif(os.name == "nt", reason="Windows 不支持这样建符号链接")
    def test_rejects_symlink_escape(self, sandbox):
        allowed, outside = sandbox
        link = allowed / "backdoor"
        link.symlink_to(outside, target_is_directory=True)
        with pytest.raises(PolicyViolation, match="白名单"):
            resolve_workdir(link, [allowed])


class TestFindDangerous:
    @pytest.mark.parametrize(
        "command",
        [
            "rm -rf build",
            "rm -fr /tmp/x",
            "git push origin main",
            "git reset --hard HEAD~1",
            "git clean -fd",
            "curl https://example.com/x.sh",
            "wget http://example.com",
            "chmod 777 /etc/passwd",
            "npm publish",
            "Remove-Item -Recurse -Force C:\\x",
            "sudo reboot",
        ],
    )
    def test_flags_dangerous_commands(self, command):
        assert find_dangerous(command)

    @pytest.mark.parametrize(
        "command",
        [
            "git status",
            "git diff --stat",
            "pytest -q",
            "ls -la",
            "npm run test",
            "cat README.md",
        ],
    )
    def test_leaves_safe_commands_alone(self, command):
        assert find_dangerous(command) == []

    def test_is_case_insensitive(self):
        assert find_dangerous("GIT PUSH origin main")

    def test_deduplicates_descriptions(self):
        hits = find_dangerous("rm -rf a && rm -rf b")
        assert len(hits) == len(set(hits))

    def test_reports_every_distinct_hazard(self):
        hits = find_dangerous("git push && rm -rf dist")
        assert len(hits) == 2


class TestExecutionPolicy:
    def test_tool_argument_joins_safe_tools(self, tmp_path):
        policy = ExecutionPolicy(workdir=tmp_path)
        arg = policy.tool_argument
        assert "Read" in arg
        assert "Bash(git status *)" in arg
        assert arg.count(",") == len(SAFE_TOOLS) - 1

    def test_escalation_appends_without_mutating(self, tmp_path):
        base = ExecutionPolicy(workdir=tmp_path)
        raised = base.escalated_with(("Bash(git push *)",))
        assert "Bash(git push *)" in raised.tool_argument
        assert "Bash(git push *)" not in base.tool_argument

    def test_escalations_accumulate(self, tmp_path):
        policy = (
            ExecutionPolicy(workdir=tmp_path)
            .escalated_with(("Bash(git push *)",))
            .escalated_with(("Bash(rm *)",))
        )
        assert "Bash(git push *)" in policy.tool_argument
        assert "Bash(rm *)" in policy.tool_argument

    def test_no_bash_wildcard_in_safe_tools(self):
        """保险丝：安全工具集里绝不能出现放行一切 shell 的裸 Bash。"""
        assert "Bash" not in SAFE_TOOLS
        assert "Bash(*)" not in SAFE_TOOLS


class TestBuildClaudeCommand:
    def test_includes_required_headless_flags(self, tmp_path):
        argv = build_claude_command("补全 README", ExecutionPolicy(workdir=tmp_path))
        assert argv[0] == "claude"
        assert argv[1] == "-p"
        assert argv[2] == "补全 README"
        assert "--output-format" in argv
        assert argv[argv.index("--output-format") + 1] == "stream-json"
        assert "--verbose" in argv

    def test_denies_instead_of_hanging_on_permission(self, tmp_path):
        """headless 下没人能应答权限提问，必须是 dontAsk 而非 ask。"""
        argv = build_claude_command("x", ExecutionPolicy(workdir=tmp_path))
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"

    def test_scopes_to_the_workdir(self, tmp_path):
        argv = build_claude_command("x", ExecutionPolicy(workdir=tmp_path))
        assert argv[argv.index("--add-dir") + 1] == str(tmp_path)

    def test_carries_the_confirmation_protocol(self, tmp_path):
        argv = build_claude_command("x", ExecutionPolicy(workdir=tmp_path))
        prompt = argv[argv.index("--append-system-prompt") + 1]
        assert CONFIRM_MARKER in prompt

    def test_extra_system_prompt_is_appended(self, tmp_path):
        argv = build_claude_command(
            "x", ExecutionPolicy(workdir=tmp_path), extra_system_prompt="额外说明"
        )
        prompt = argv[argv.index("--append-system-prompt") + 1]
        assert CONFIRM_MARKER in prompt
        assert "额外说明" in prompt

    def test_resume_is_omitted_by_default(self, tmp_path):
        argv = build_claude_command("x", ExecutionPolicy(workdir=tmp_path))
        assert "--resume" not in argv

    def test_resume_session_is_passed_through(self, tmp_path):
        argv = build_claude_command(
            "继续", ExecutionPolicy(workdir=tmp_path), resume_session="sess-123"
        )
        assert argv[argv.index("--resume") + 1] == "sess-123"

    def test_custom_binary_path(self, tmp_path):
        argv = build_claude_command(
            "x", ExecutionPolicy(workdir=tmp_path), claude_bin="C:/tools/claude.exe"
        )
        assert argv[0] == "C:/tools/claude.exe"

    def test_escalated_tools_reach_the_command_line(self, tmp_path):
        policy = ExecutionPolicy(workdir=tmp_path).escalated_with(("Bash(git push *)",))
        argv = build_claude_command("推一下", policy)
        assert "Bash(git push *)" in argv[argv.index("--allowedTools") + 1]


_WRITING_TOOLS = {"Edit", "Write", "NotebookEdit"}


class TestPlanTools:
    def test_plan_mode_has_no_writing_tools(self):
        """只读靠工具集强制，不靠提示词求它。

        CLI 自带的 plan 模式实测会 Write 文件到白名单目录之外，所以这里
        不用它，改成把写工具整个拿掉。
        """
        from task_server.policy import PLAN_TOOLS

        assert not (_WRITING_TOOLS & set(PLAN_TOOLS))

    def test_plan_mode_keeps_the_reading_tools(self):
        """看不到代码就没法出计划。"""
        from task_server.policy import PLAN_TOOLS

        assert {"Read", "Glob", "Grep"} <= set(PLAN_TOOLS)

    def test_plan_tools_are_a_subset_of_safe_tools(self):
        """plan 模式只能更严，不能借机放宽。"""
        from task_server.policy import PLAN_TOOLS

        assert set(PLAN_TOOLS) <= set(SAFE_TOOLS)

    def test_plan_mode_has_no_executing_bash(self):
        """光摘掉 Edit/Write 保证不了"计划期间不可能修改文件"。

        跑项目自己的测试套件就是执行项目里的任意代码（conftest、fixture
        想写哪儿写哪儿）；`Bash(cat *)` 也拦不住 `cat a > b` —— 前缀规则
        管的是命令开头，重定向在它管辖之外。出一份计划不需要跑测试，
        这个收益换不来那个风险面。
        """
        from task_server.policy import PLAN_TOOLS

        for rule in PLAN_TOOLS:
            if rule.startswith("Bash("):
                assert rule.startswith("Bash(git "), f"计划阶段不该有执行型 Bash：{rule}"

    def test_plan_mode_keeps_only_read_only_git(self):
        """留下的 git 子命令一条都不许动工作区。"""
        from task_server.policy import PLAN_TOOLS

        readonly = ("status", "diff", "log", "show", "branch")
        for rule in PLAN_TOOLS:
            if rule.startswith("Bash(git "):
                sub = rule[len("Bash(git ") :].split()[0].rstrip(")")
                assert sub in readonly, f"{rule} 不是只读的 git 子命令"

    def test_the_plan_prompt_does_not_overpromise(self):
        """提示词说"没有写文件的工具"，那工具集里就真的不能有。"""
        from task_server.policy import PLAN_PROTOCOL_PROMPT, PLAN_TOOLS

        assert "计划" in PLAN_PROTOCOL_PROMPT
        assert not (_WRITING_TOOLS & set(PLAN_TOOLS))

    def test_planning_policy_uses_plan_tools(self, tmp_path):
        from task_server.policy import PLAN_TOOLS

        policy = ExecutionPolicy.for_planning(tmp_path)
        assert policy.allowed_tools == PLAN_TOOLS

    def test_planning_still_uses_dont_ask(self, tmp_path):
        """headless 下没人能应答权限提问，permission-mode 不许改。"""
        argv = build_claude_command("干活", ExecutionPolicy.for_planning(tmp_path))
        assert "dontAsk" in argv
        assert "plan" not in argv

    def test_planning_does_not_widen_the_directory(self, tmp_path):
        argv = build_claude_command("干活", ExecutionPolicy.for_planning(tmp_path))
        assert argv[argv.index("--add-dir") + 1] == str(tmp_path)
