# SPDX-License-Identifier: AGPL-3.0-only
"""安全边界测试。这一层是电话线到 shell 之间唯一的闸门，覆盖要够狠。

M2 之后这里少了两大块：``build_claude_command``（不再拼 argv，SDK 直接吃
``ClaudeAgentOptions``）和 ``PLAN_TOOLS``（不再手工维护一份只读工具集，
plan 模式换成了 SDK 原生的 ``permission_mode="plan"``）。红线和目录白名单
在这里测常量本身，实际拦截行为在 ``test_runner.py`` 的 hook 测试里。
"""

from __future__ import annotations

import os

import pytest

from task_server.policy import (
    EXTRA_SYSTEM_PROMPT,
    RED_LINE_TOOLS,
    SAFE_TOOLS,
    ExecutionPolicy,
    PolicyViolation,
    contains,
    path_allowed,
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


class TestToolTiers:
    """三档权限：白名单自动、灰区问按钮、红线硬拒。"""

    def test_safe_tools_cover_reading_and_editing(self):
        assert "Read" in SAFE_TOOLS
        assert "Edit" in SAFE_TOOLS
        # 调研类任务没有它一步都走不动
        assert "WebSearch" in SAFE_TOOLS

    def test_webfetch_stays_in_the_grey_zone(self):
        """WebFetch 能拉任意 URL，风险面比 WebSearch 大一截，每次问一句。"""
        assert "WebFetch" not in SAFE_TOOLS

    def test_bash_prefix_rules_keep_the_trailing_space(self):
        # 没有那个空格，`Bash(git diff*)` 会连 `git diff-index` 一起放行
        assert "Bash(git diff *)" in SAFE_TOOLS
        assert "Bash(git diff*)" not in SAFE_TOOLS

    def test_red_lines_are_scoped_not_bare(self):
        """裸名 deny 会把整个 Bash 从模型上下文里摘掉，那样连 ls 都跑不了。"""
        assert "Bash" not in RED_LINE_TOOLS
        assert all(rule.startswith("Bash(") for rule in RED_LINE_TOOLS)

    def test_red_lines_cover_the_never_auto_categories(self):
        joined = " ".join(RED_LINE_TOOLS)
        for fragment in ("dd ", "shutdown", "reboot", "publish"):
            assert fragment in joined

    def test_grey_zone_stays_out_of_the_red_lines(self):
        """rm / git push / curl 是灰区不是红线——用户批了就该能干。"""
        joined = " ".join(RED_LINE_TOOLS)
        for fragment in ("rm ", "git push", "curl", "chmod"):
            assert fragment not in joined


class TestSystemPrompt:
    def test_keeps_the_phone_context(self):
        assert "电话" in EXTRA_SYSTEM_PROMPT
        assert "说人话" in EXTRA_SYSTEM_PROMPT

    def test_no_text_protocol_markers_left(self):
        """标记协议整批退役了。留一句都会让模型重新开始输出它。"""
        for marker in ("NEEDS_CONFIRMATION", "NEEDS_CHOICE", "PLAN_SUMMARY", "CHOICE:"):
            assert marker not in EXTRA_SYSTEM_PROMPT

    def test_tells_the_model_to_just_call_the_tool(self):
        # 关键的一句：别停下来用文字请求授权，照常发起调用，回调会问用户
        assert "照常发起" in EXTRA_SYSTEM_PROMPT

    def test_tells_the_model_to_write_files_with_write_and_edit(self):
        """写文件走 Write / Edit（自动放行、有精确 diff），别用 Bash 重定向（每条都要批）。"""
        assert "Write / Edit" in EXTRA_SYSTEM_PROMPT
        for fragment in ("touch", "printf >>", "heredoc", "sed -i", "tee"):
            assert fragment in EXTRA_SYSTEM_PROMPT
        assert "Bash 只用来运行" in EXTRA_SYSTEM_PROMPT
        # 删除、移动照旧走 Bash，照常请用户批准——不放宽白名单。
        assert "删除、移动文件仍然用 Bash" in EXTRA_SYSTEM_PROMPT
        assert not any(rule.startswith(("Bash(touch", "Bash(printf", "Bash(echo", "Bash(tee", "Bash(sed")) for rule in SAFE_TOOLS)


class TestExecutionPolicy:
    def test_defaults_to_the_safe_set(self, sandbox):
        allowed, _ = sandbox
        policy = ExecutionPolicy(workdir=allowed)
        assert policy.allowed_tools == SAFE_TOOLS
        assert policy.disallowed_tools == RED_LINE_TOOLS

    def test_dir_whitelist_falls_back_to_the_workdir(self, sandbox):
        allowed, _ = sandbox
        assert ExecutionPolicy(workdir=allowed).dir_whitelist == [allowed]

    def test_dir_whitelist_uses_the_configured_dirs(self, sandbox):
        allowed, outside = sandbox
        policy = ExecutionPolicy(workdir=allowed / "demo", allowed_dirs=(allowed,))
        assert policy.dir_whitelist == [allowed]


# ── Ahoy 自己的安装文件夹（2026-12-12，Windows 安装包可以选位置）────────


class TestInstallFolder:
    """装到哪都一样：agent 不能在 Ahoy 的程序文件夹里干活；外面那一圈照常能用。"""

    @pytest.fixture
    def tree(self, tmp_path, monkeypatch):
        from task_server import policy as policy_module

        project = tmp_path / "code" / "acme"
        install = project / "tools" / "Ahoy 安装"          # 装在一个项目树里面，名字带空格和中文
        (install / "python").mkdir(parents=True)
        (project / "src").mkdir()
        monkeypatch.setenv(policy_module.ENV_INSTALL_DIR, str(install))
        return project.resolve(), install.resolve()

    def test_without_the_variable_nothing_changes(self, tmp_path, monkeypatch):
        from task_server import policy as policy_module

        monkeypatch.delenv(policy_module.ENV_INSTALL_DIR, raising=False)
        assert policy_module.install_dir() is None
        assert not policy_module.inside_install_dir(tmp_path)
        assert path_allowed(tmp_path / "x.py", [tmp_path])

    def test_the_install_folder_cannot_be_added(self, tree):
        from task_server.allowlist import CODE_AHOY, AllowlistError, check_addable

        project, install = tree
        for refused in (install, install / "python"):
            with pytest.raises(AllowlistError) as caught:
                check_addable(refused)
            assert caught.value.code == CODE_AHOY

    def test_the_tree_around_it_stays_usable(self, tree):
        """装在项目树里，不会让那个项目用不了：项目照常加、照常当工作目录、里面的文件照常能改。"""
        from task_server.allowlist import AllowlistError, check_addable

        project, install = tree
        try:
            resolved, _ = check_addable(project)
        except AllowlistError as exc:                      # 测试临时目录在 Windows 上可能落在别的拒绝规则里
            pytest.skip(f"the temporary folder itself is refused here ({exc.code})")
        assert resolved == project
        assert resolve_workdir(project, [project]) == project
        assert path_allowed(project / "src" / "main.py", [project])
        assert path_allowed(project / "tools" / "other.txt", [project])

    def test_but_not_the_program_files_inside_it(self, tree):
        from task_server.policy import CODE_WORKDIR_IS_AHOY

        project, install = tree
        assert not path_allowed(install / "python" / "Lib" / "site-packages" / "task_server" / "policy.py", [project])
        assert not path_allowed(install / "ahoy.ico", [project])
        assert not path_allowed(install, [project, install])            # 就算有人手写进 ALLOWED_DIRS 也不放
        for inside in (install, install / "python"):
            with pytest.raises(PolicyViolation) as caught:
                resolve_workdir(inside, [project, install])
            assert caught.value.code == CODE_WORKDIR_IS_AHOY
        from task_server.i18n import localize_detail

        english = localize_detail(str(caught.value), "en")
        assert english.endswith("is the folder Ahoy is installed in. The agent can't work there.")
