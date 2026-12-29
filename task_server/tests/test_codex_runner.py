# SPDX-License-Identifier: AGPL-3.0-only
"""Codex 执行器（2026-11-14，docs/2026-11-14-接入Codex.md）。

跑的是**真的** :func:`task_server.codex_runner.run_task` 和真的 stdio JSON-RPC 客户端，对面是
``fake_codex_app_server.py``——一个按剧本演的假 ``codex app-server``（不联网、不要登录）。
测的是映射有没有对上：Codex 的 item → 我们的 transcript 事件，Codex 的审批请求 → 三档权限
（红线硬拒 / 只读自动放 / 其余问人），补丁 → file_diff，打断 → ``turn/interrupt``。

最后一个测试是真机冒烟（``CODEX_LIVE=1`` 才跑），会用本机 codex login 的账号发一个极小的请求。
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from task_server import codex_runner
from task_server import executor as executor_module
from task_server import providers as providers_module
from task_server.codex_runner import (
    CODEX_SYSTEM_PROMPT,
    PLAN_PREFACE,
    error_text,
    launch_args,
    run_task,
    safe_by_rules,
    unwrap_shell,
)
from task_server.executor import TaskExecutor
from task_server.images import StoredImage
from task_server.policy import SAFE_TOOLS, ExecutionPolicy
from task_server.providers import (
    CODEX,
    CODEX_BLOCKED,
    CODEX_BLOCKED_EN,
    CODEX_KEY_ENV,
    CODEX_NOT_LOGGED_IN,
    CodexLogin,
    Launch,
    MemoryKeys,
    ProviderError,
    ProviderRegistry,
    codex_blocked,
    describe_failure,
    localize_provider_error,
    parse_login_status,
)
from task_server.runner import Decision, RunResult, ToolRequest
from task_server.store import TaskStatus

from conftest import wait_status
from fakecli import fake_cli

FAKE = Path(__file__).with_name("fake_codex_app_server.py")
SECRET = "sk-codex-test-0000"


# ── 搭台子 ──────────────────────────────────────────────


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("hello\nline2\n", encoding="utf-8")
    return root.resolve()


@pytest.fixture
def policy(project):
    return ExecutionPolicy(workdir=project, allowed_dirs=(project,))


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    """造一个可执行的假 codex，返回 (路径, 写剧本的函数, 读日志的函数)。"""
    # Windows 上是 codex.cmd 垫片（和 npm 装出来的一个形状），见 fakecli。
    binary = fake_cli(
        tmp_path / "bin" / "codex",
        f"import runpy\nrunpy.run_path({str(FAKE)!r}, run_name='__main__')\n",
    )
    scenario = tmp_path / "scenario.json"
    log_file = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_CODEX_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log_file))

    def script(data: dict) -> None:
        scenario.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def received() -> list[dict]:
        if not log_file.exists():
            return []
        return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]

    return str(binary), script, received


class Recorder:
    """记事件 + 当 decide：按脚本答，答之前记下问了什么。"""

    def __init__(self, *answers: Decision) -> None:
        self.answers = list(answers)
        self.asked: list[ToolRequest] = []
        self.events: list[tuple[str, dict]] = []

    async def decide(self, request: ToolRequest) -> Decision:
        self.asked.append(request)
        return self.answers.pop(0) if self.answers else Decision(allow=True)

    def on_event(self, kind: str, payload: dict) -> None:
        self.events.append((kind, payload))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.events]

    def of(self, kind: str) -> list[dict]:
        return [p for k, p in self.events if k == kind]


def item(kind: str, item_id: str, **fields) -> dict:
    return {"type": kind, "id": item_id, **fields}


def started(it: dict) -> dict:
    return {"notify": "item/started", "params": {"item": it}}


def completed(it: dict) -> dict:
    return {"notify": "item/completed", "params": {"item": it}}


def message(text: str, phase: str = "final_answer", item_id: str = "msg-1") -> dict:
    return completed(item("agentMessage", item_id, text=text, phase=phase))


def command_steps(item_id: str, command: str, cwd: str, *, actions=None, then=None) -> list[dict]:
    wrapped = f"/bin/zsh -lc '{command}'"
    base = item("commandExecution", item_id, command=wrapped, cwd=cwd, status="inProgress",
                commandActions=actions or [{"type": "unknown", "command": command}])
    return [
        started(base),
        {
            "request": "item/commandExecution/requestApproval",
            "params": {"kind": "command", "itemId": item_id, "command": wrapped, "cwd": cwd,
                       "commandActions": base["commandActions"]},
            "then": then or {
                "accept": [completed({**base, "status": "completed", "aggregatedOutput": "ok\n", "exitCode": 0})],
                "acceptForSession": [completed({**base, "status": "completed", "aggregatedOutput": "ok\n", "exitCode": 0})],
                "*": [completed({**base, "status": "declined"})],
            },
        },
    ]


def decisions(received: list[dict]) -> list[str]:
    return [
        m["result"]["decision"] for m in received
        if "result" in m and isinstance(m.get("result"), dict) and "decision" in m["result"]
    ]


def sent(received: list[dict], method: str) -> list[dict]:
    return [m.get("params") or {} for m in received if m.get("method") == method]


async def go(binary, policy, rec, **kwargs) -> RunResult:
    return await asyncio.wait_for(
        run_task(
            kwargs.pop("instruction", "看看目录"),
            policy,
            decide=rec.decide,
            codex_bin=binary,
            on_event=rec.on_event,
            **kwargs,
        ),
        timeout=30,
    )


# ── 纯函数 ──────────────────────────────────────────────


class TestHelpers:
    def test_unwrap_shell(self):
        assert unwrap_shell("/bin/zsh -lc 'git status'") == "git status"
        assert unwrap_shell("bash -c 'ls -la'") == "ls -la"
        assert unwrap_shell("/bin/zsh -lc ls") == "ls"
        assert unwrap_shell("python x.py") == "python x.py"
        assert unwrap_shell("echo 'unbalanced") == "echo 'unbalanced"

    def test_safe_rules_are_conservative(self):
        assert safe_by_rules("git status", SAFE_TOOLS)
        assert safe_by_rules("git diff HEAD~1", SAFE_TOOLS)
        assert safe_by_rules("pytest -q", SAFE_TOOLS)
        assert not safe_by_rules("git status && rm -rf x", SAFE_TOOLS)
        assert not safe_by_rules("cat a.txt > b.txt", SAFE_TOOLS)
        assert not safe_by_rules("git diff-index HEAD", SAFE_TOOLS)
        assert not safe_by_rules("rm a.txt", SAFE_TOOLS)

    def test_error_text_digs_out_the_inner_message(self):
        raw = {
            "message": json.dumps({"type": "error", "status": 400, "error": {
                "message": "The 'gpt-x' model is not supported", "code": "model_not_found"}}),
            "codexErrorInfo": "other",
        }
        assert error_text(raw) == "The 'gpt-x' model is not supported（model_not_found）"
        assert "usageLimitExceeded" in error_text({"message": "limit", "codexErrorInfo": "usageLimitExceeded"})
        assert "httpConnectionFailed 503" in error_text(
            {"message": "x", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}}}
        )

    def test_launch_args_only_configure_a_provider_with_a_key(self):
        assert launch_args(None) == ["app-server"]
        provider = ProviderRegistry(None, MemoryKeys()).get(CODEX)
        plain = Launch(provider=provider, env={}, model="m")
        assert launch_args(plain) == ["app-server"]
        keyed = Launch(provider=provider, env={CODEX_KEY_ENV: SECRET}, model="m")
        args = launch_args(keyed)
        assert any(f'env_key="{CODEX_KEY_ENV}"' in a for a in args)
        assert SECRET not in " ".join(args), "Key 只走环境变量，不进 argv"

    def test_parse_login_status(self):
        assert parse_login_status(0, "Logged in using ChatGPT") == "chatgpt"
        assert parse_login_status(0, "Logged in using an API key - sk-***") == "apikey"
        assert parse_login_status(1, "Not logged in") is None
        assert parse_login_status(0, "Not logged in") is None


# ── 跑起来 ──────────────────────────────────────────────


class TestRun:
    async def test_messages_commands_and_result(self, fake_codex, policy, project):
        binary, script, received = fake_codex
        script({"turns": [[
            message("我先看看目录", phase="commentary", item_id="m0"),
            *command_steps("c1", "ls", str(project), actions=[{"type": "listFiles", "command": "ls", "path": None}]),
            {"notify": "thread/tokenUsage/updated", "params": {"tokenUsage": {"total": {
                "inputTokens": 10, "cachedInputTokens": 2, "outputTokens": 3}}}},
            message("看完了，目录里只有一个文件。"),
        ]]})
        rec = Recorder()
        result = await go(binary, policy, rec, task_model="gpt-test")

        assert result.ok and result.session_id == "thread-1"
        assert result.result_text == "看完了，目录里只有一个文件。"
        assert result.cost_usd is None
        assert rec.asked == [], "只读命令不问人"
        assert decisions(received()) == ["accept"]
        assert rec.kinds()[0] == "user_instruction"
        assert [p["text"] for p in rec.of("assistant_text")] == ["我先看看目录", "看完了，目录里只有一个文件。"]
        assert rec.of("tool_use")[0] == {"tool_use_id": "c1", "name": "Bash", "input": {"command": "ls"}}
        assert rec.of("tool_result")[0]["content"] == "ok\n"
        final = rec.of("result")[0]
        assert final["session_id"] == "thread-1" and final["usage"]["output_tokens"] == 3

        start = sent(received(), "thread/start")[0]
        assert start["approvalsReviewer"] == "user", "不能交给用户 config 里的自动审查"
        assert start["approvalPolicy"] == "untrusted"
        assert start["developerInstructions"] == CODEX_SYSTEM_PROMPT
        assert start["model"] == "gpt-test"
        turn = sent(received(), "turn/start")[0]
        assert turn["sandboxPolicy"]["type"] == "workspaceWrite"
        assert str(project) in turn["sandboxPolicy"]["writableRoots"]
        assert turn["sandboxPolicy"]["networkAccess"] is False

    async def test_grey_command_asks_and_accept_runs_it(self, fake_codex, policy, project):
        binary, script, received = fake_codex
        script({"turns": [[*command_steps("c1", "curl -sS https://example.com", str(project)), message("好了")]]})
        rec = Recorder(Decision(allow=True, remember=True))
        result = await go(binary, policy, rec)

        assert result.ok
        assert len(rec.asked) == 1
        asked = rec.asked[0]
        assert asked.kind == "confirm" and asked.tool_name == "Bash" and asked.tool_use_id == "c1"
        assert asked.description == "执行命令 curl -sS https://example.com，访问的是 example.com"
        assert decisions(received()) == ["acceptForSession"]
        assert "permission_request" in rec.kinds() and "permission_decision" in rec.kinds()

    async def test_deny_with_interrupt_cancels_the_turn(self, fake_codex, policy, project):
        binary, script, received = fake_codex
        script({"turns": [[*command_steps("c1", "rm a.txt", str(project)), message("没删")]]})
        rec = Recorder(Decision(allow=False, message="用户拒绝了", interrupt=True))
        await go(binary, policy, rec)
        assert decisions(received()) == ["cancel"]
        result_rows = rec.of("tool_result")
        assert result_rows[0]["is_error"] and result_rows[0]["content"] == "用户拒绝了"

    async def test_red_line_is_refused_without_asking(self, fake_codex, policy, project):
        binary, script, received = fake_codex
        script({"turns": [[*command_steps("c1", "sudo dd if=/dev/zero of=/dev/disk2", str(project)), message("不行")]]})
        rec = Recorder()
        await go(binary, policy, rec)
        assert rec.asked == []
        assert decisions(received()) == ["decline"]
        assert "磁盘级操作" in rec.of("tool_result")[0]["content"]

    async def test_cwd_outside_whitelist_is_refused(self, fake_codex, policy, tmp_path):
        binary, script, received = fake_codex
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        script({"turns": [[*command_steps("c1", "ls", str(outside),
                                          actions=[{"type": "listFiles", "command": "ls", "path": None}]),
                           message("x")]]})
        rec = Recorder()
        await go(binary, policy, rec)
        assert rec.asked == [] and decisions(received()) == ["decline"]

    async def test_read_outside_whitelist_asks(self, fake_codex, policy, project):
        binary, script, received = fake_codex
        script({"turns": [[*command_steps("c1", "cat /etc/hosts", str(project),
                                          actions=[{"type": "read", "command": "cat /etc/hosts",
                                                    "name": "hosts", "path": "/etc/hosts"}]),
                           message("x")]]})
        rec = Recorder(Decision(allow=True))
        await go(binary, policy, rec)
        assert len(rec.asked) == 1

    async def test_command_that_writes_a_file_reports_a_diff(self, fake_codex, policy, project):
        binary, script, received = fake_codex
        target = project / "made.txt"
        base = item("commandExecution", "c1", command="/bin/zsh -lc 'make it'", cwd=str(project),
                    status="inProgress", commandActions=[{"type": "unknown", "command": "make it"}])
        script({"turns": [[
            started(base),
            {"request": "item/commandExecution/requestApproval",
             "params": {"kind": "command", "itemId": "c1", "command": base["command"], "cwd": str(project)},
             "then": {"accept": [
                 {"write": str(target), "content": "new\n"},
                 completed({**base, "status": "completed", "aggregatedOutput": "", "exitCode": 0}),
             ]}},
            message("建好了"),
        ]]})
        rec = Recorder(Decision(allow=True))
        await go(binary, policy, rec)
        diffs = rec.of("file_diff")
        assert diffs and diffs[0]["via_tool_use_id"] == "c1"
        summary = rec.of("change_summary")[0]
        assert [f["name"] for f in summary["files"]] == ["made.txt"]

    async def test_patch_is_auto_accepted_and_diffed(self, fake_codex, policy, project):
        binary, script, received = fake_codex
        target = project / "a.txt"
        change = {"path": str(target), "kind": {"type": "update", "move_path": None},
                  "diff": "@@ -1,2 +1,2 @@\n-hello\n+world\n line2\n"}
        fc = item("fileChange", "f1", changes=[change], status="inProgress")
        script({"turns": [[
            started(fc),
            {"request": "item/fileChange/requestApproval", "params": {"itemId": "f1"},
             "then": {"accept": [
                 {"write": str(target), "content": "world\nline2\n"},
                 completed({**fc, "status": "completed"}),
             ]}},
            message("改好了"),
        ]]})
        saved = []
        rec = Recorder()
        result = await go(binary, policy, rec, save_diff=lambda *args: saved.append(args))

        assert rec.asked == [] and decisions(received()) == ["accept"]
        assert result.changed_files == [str(target)]
        use = rec.of("tool_use")[0]
        assert use == {"tool_use_id": "f1#0", "name": "Edit", "input": {"file_path": str(target)}}
        diff = rec.of("file_diff")[0]
        assert diff["tool_use_id"] == "f1#0" and diff["added"] == 1 and diff["removed"] == 1
        kinds = rec.kinds()
        assert kinds.index("file_diff") < kinds.index("tool_result"), "diff 排在结果前面（和 Claude 一样）"
        assert rec.of("change_summary")[0]["files"][0]["name"] == "a.txt"
        assert saved, "完整 diff 存起来按需取"

    async def test_patch_outside_whitelist_is_declined(self, fake_codex, policy, tmp_path):
        binary, script, received = fake_codex
        outside = tmp_path / "secret.txt"
        fc = item("fileChange", "f1", changes=[{"path": str(outside), "kind": {"type": "add"}, "diff": "x\n"}],
                  status="inProgress")
        script({"turns": [[
            started(fc),
            {"request": "item/fileChange/requestApproval", "params": {"itemId": "f1"},
             "then": {"*": [completed({**fc, "status": "declined"})]}},
            message("没写"),
        ]]})
        rec = Recorder()
        await go(binary, policy, rec)
        assert decisions(received()) == ["decline"] and rec.asked == []
        assert not outside.exists()
        assert "白名单" in rec.of("tool_result")[0]["content"]

    async def test_deleting_a_file_asks(self, fake_codex, policy, project):
        binary, script, received = fake_codex
        target = project / "a.txt"
        fc = item("fileChange", "f1", changes=[{"path": str(target), "kind": {"type": "delete"}, "diff": "hello\n"}],
                  status="inProgress")
        script({"turns": [[
            started(fc),
            {"request": "item/fileChange/requestApproval", "params": {"itemId": "f1"},
             "then": {"accept": [{"delete": str(target)}, completed({**fc, "status": "completed"})]}},
            message("删了"),
        ]]})
        rec = Recorder(Decision(allow=True))
        await go(binary, policy, rec)
        assert rec.asked[0].description == "删除文件 a.txt"
        assert rec.of("file_diff")[0]["change"] == "deleted"

    async def test_images_go_in_as_local_images(self, fake_codex, policy, tmp_path):
        binary, script, received = fake_codex
        picture = tmp_path / "p.jpg"
        picture.write_bytes(b"\xff\xd8\xff\xe0fake")
        script({"turns": [[message("看到了")]]})
        rec = Recorder()
        image = StoredImage(id="img1", session_id="s", width=4, height=3, path=picture)
        await go(binary, policy, rec, images=[image], preface="上一条被打断了")
        items = sent(received(), "turn/start")[0]["input"]
        assert items[0]["type"] == "text" and items[0]["text"].startswith("上一条被打断了")
        assert items[1] == {"type": "localImage", "path": str(picture)}
        assert rec.of("user_instruction")[0]["images"] == [image.ref()]

    async def test_resume_uses_the_thread_and_falls_back(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"turns": [[message("接着来")]]})
        result = await go(binary, policy, Recorder(), resume_session="thread-old")
        assert result.session_id == "thread-old"
        assert sent(received(), "thread/resume")[0]["threadId"] == "thread-old"
        assert sent(received(), "thread/start") == []

    async def test_resume_failure_starts_a_new_thread(self, fake_codex, policy, tmp_path):
        binary, script, received = fake_codex
        script({"resume_error": True, "turns": [[message("新开的")]]})
        result = await go(binary, policy, Recorder(), resume_session="gone")
        assert result.ok and result.session_id == "thread-1"

    async def test_plan_mode_asks_then_runs_a_second_turn(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"turns": [[message("## 计划\n1. 改 a.txt")], [message("按计划改完了", item_id="m2")]]})
        rec = Recorder(Decision(allow=True))
        result = await go(binary, policy, rec, plan_mode=True)

        assert result.ok and result.result_text == "按计划改完了"
        assert rec.asked[0].kind == "plan" and rec.asked[0].plan_text == "## 计划\n1. 改 a.txt"
        turns = sent(received(), "turn/start")
        assert turns[0]["sandboxPolicy"]["type"] == "readOnly"
        assert PLAN_PREFACE in turns[0]["input"][0]["text"]
        assert turns[1]["sandboxPolicy"]["type"] == "workspaceWrite"
        assert any(p["name"] == "ExitPlanMode" for p in rec.of("tool_use"))

    async def test_plan_rejected_ends_the_run(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"turns": [[message("计划")]]})
        rec = Recorder(Decision(allow=False, interrupt=True))
        result = await go(binary, policy, rec, plan_mode=True)
        assert result.interrupted and len(sent(received(), "turn/start")) == 1

    async def test_cancel_interrupts_the_turn(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"turns": [[message("开始干", phase="commentary"), {"wait_interrupt": True}]]})
        cancel = asyncio.Event()
        rec = Recorder()
        task = asyncio.create_task(go(binary, policy, rec, cancel=cancel))
        for _ in range(200):
            if rec.of("assistant_text"):
                break
            await asyncio.sleep(0.02)
        cancel.set()
        result = await task
        assert result.interrupted
        assert sent(received(), "turn/interrupt")[0]["threadId"] == "thread-1"
        assert result.session_id == "thread-1", "打断了也记下 thread id，下一句能续"

    async def test_timeout_interrupts(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"turns": [[{"wait_interrupt": True}]]})
        result = await go(binary, policy, Recorder(), timeout=1.5)
        assert result.timed_out and not result.ok
        assert "超过" in result.error
        assert sent(received(), "turn/interrupt")

    async def test_failed_turn_reports_the_reason(self, fake_codex, policy):
        binary, script, _ = fake_codex
        inner = json.dumps({"error": {"message": "The 'gpt-x' model is not supported", "code": "model_not_found"}})
        script({"turns": [[{"complete": "failed", "error": {"message": inner, "codexErrorInfo": "other"}}]]})
        rec = Recorder()
        result = await go(binary, policy, rec)
        assert not result.ok and "model_not_found" in result.error
        assert rec.of("result")[0]["is_error"] is True
        provider = ProviderRegistry(None, MemoryKeys()).get(CODEX)
        assert describe_failure(provider, result.error) == f"Codex (GPT) 出错了：它不认模型名 {provider.model}"

    async def test_not_logged_in(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"account": None, "turns": []})
        rec = Recorder()
        result = await go(binary, policy, rec)
        assert not result.ok and result.error == CODEX_NOT_LOGGED_IN
        assert sent(received(), "turn/start") == []
        assert rec.of("error")[0]["message"] == CODEX_NOT_LOGGED_IN

    async def test_crash_is_a_failure_not_a_hang(self, fake_codex, policy):
        binary, script, _ = fake_codex
        script({"turns": [[{"exit": 3}]]})
        result = await go(binary, policy, Recorder())
        assert not result.ok and "意外退出" in result.error

    @pytest.mark.parametrize("lang, expected", [("zh", CODEX_BLOCKED), ("en", CODEX_BLOCKED_EN)])
    async def test_killed_before_the_handshake_says_macos_blocked_it(self, policy, monkeypatch, lang, expected):
        monkeypatch.setattr(providers_module, "_MACOS", True)
        rec = Recorder()
        result = await run_task(
            "看看", policy, decide=rec.decide, on_event=rec.on_event, lang=lang,
            client_factory=lambda: _dead_client(-9),
        )
        assert not result.ok and result.error == expected
        assert rec.of("error")[0]["message"] == expected

    async def test_other_early_exits_keep_the_plain_message(self, policy, monkeypatch):
        monkeypatch.setattr(providers_module, "_MACOS", True)
        result = await run_task("看看", policy, decide=Recorder().decide, client_factory=lambda: _dead_client(3))
        assert not result.ok and "意外退出" in result.error
        # 不是 macOS：被 SIGKILL 也不往「被 macOS 拦了」上说。
        monkeypatch.setattr(providers_module, "_MACOS", False)
        result = await run_task("看看", policy, decide=Recorder().decide, client_factory=lambda: _dead_client(-9))
        assert not result.ok and "意外退出" in result.error

    @pytest.mark.parametrize("code, blocked", [(errno.EPERM, True), (errno.EACCES, False)])
    async def test_spawn_refused_by_macos(self, policy, monkeypatch, code, blocked):
        monkeypatch.setattr(providers_module, "_MACOS", True)

        async def refuse():
            raise PermissionError(code, "refused")

        result = await run_task("看看", policy, decide=Recorder().decide, client_factory=refuse)
        assert not result.ok
        assert (result.error == CODEX_BLOCKED) is blocked
        assert ("起不来" in result.error) is not blocked

    async def test_user_input_question_maps_to_a_choice(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"turns": [[
            {"request": "item/tool/requestUserInput", "params": {"itemId": "q1", "isBlocking": True, "questions": [
                {"id": "lang", "header": "语言", "question": "用哪种语言？", "isOther": False, "isSecret": False,
                 "options": [{"label": "Python", "description": ""}, {"label": "Go", "description": ""}]}]}},
            message("用 Go"),
        ]]})
        rec = Recorder(Decision(allow=True, answer="Go"))
        await go(binary, policy, rec)
        assert rec.asked[0].kind == "choice" and rec.asked[0].options == ("Python", "Go")
        answer = [m for m in received() if isinstance(m.get("result"), dict) and "answers" in m["result"]][0]
        assert answer["result"]["answers"] == {"lang": {"answers": ["Go"]}}

    async def test_missing_cli(self, policy):
        with pytest.raises(codex_runner.CodexNotFound):
            await run_task("x", policy, decide=Recorder().decide, codex_bin="/nope/codex")


ROUTING = "workspace routing discovery timed out"
UNREACHABLE = {
    "zh": "Codex 连不上 OpenAI 的服务器，看看这台电脑的网络或代理",
    "en": "Codex couldn't reach OpenAI's servers. Check this computer's network or proxy.",
}


class TestStartupTimeouts:
    """起步时 Codex 连 OpenAI 超时（2026-12-29）：什么都没跑，换个进程重来；不许悄悄换对话。"""

    @pytest.fixture(autouse=True)
    def no_waits(self, monkeypatch):
        monkeypatch.setattr(codex_runner, "STARTUP_RETRY_WAITS", (0.0, 0.0))

    @pytest.mark.parametrize("method", ["account/read", "thread/start"])
    async def test_a_transient_timeout_is_retried_in_a_new_process(self, fake_codex, policy, method):
        binary, script, received = fake_codex
        script({"errors": {method: [ROUTING, ROUTING]}, "turns": [[message("好了")]]})
        rec = Recorder()
        result = await go(binary, policy, rec)
        assert result.ok and result.result_text == "好了"
        assert len(sent(received(), "initialize")) == 3
        assert len(sent(received(), "turn/start")) == 1
        assert rec.of("error") == [] and len(rec.of("user_instruction")) == 1

    async def test_resume_timeout_keeps_the_same_conversation(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"errors": {"thread/resume": [ROUTING]}, "turns": [[message("接着")]]})
        result = await go(binary, policy, Recorder(), resume_session="thread-old")
        assert result.ok and result.session_id == "thread-old"
        assert sent(received(), "thread/start") == []

    async def test_resume_that_keeps_timing_out_fails_instead_of_starting_over(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"errors": {"thread/resume": [ROUTING] * 9}})
        result = await go(binary, policy, Recorder(), resume_session="thread-old")
        assert not result.ok and result.error == UNREACHABLE["zh"]
        assert result.session_id is None, "执行器不覆盖会话上存着的对话 id"
        assert sent(received(), "thread/start") == []

    @pytest.mark.parametrize("lang", ["zh", "en"])
    async def test_giving_up_says_it_plainly(self, fake_codex, policy, lang):
        binary, script, received = fake_codex
        script({"errors": {"account/read": [ROUTING] * 9}})
        rec = Recorder()
        result = await go(binary, policy, rec, lang=lang)
        assert not result.ok and result.error == UNREACHABLE[lang]
        assert [e["message"] for e in rec.of("error")] == [UNREACHABLE[lang]]
        assert len(sent(received(), "account/read")) == codex_runner.STARTUP_ATTEMPTS
        provider = ProviderRegistry(None, MemoryKeys()).get(CODEX)
        assert describe_failure(provider, result.error, lang) == UNREACHABLE[lang]

    @pytest.mark.parametrize(
        "error", ["401 Unauthorized: request timed out", "not logged in", "MCP client timed out", "bad request"]
    )
    async def test_other_errors_are_not_retried(self, fake_codex, policy, error):
        binary, script, received = fake_codex
        script({"errors": {"account/read": [error]}})
        result = await go(binary, policy, Recorder())
        assert not result.ok and error in result.error
        assert len(sent(received(), "initialize")) == 1

    async def test_no_retry_once_startup_has_taken_too_long(self, fake_codex, policy, monkeypatch):
        monkeypatch.setattr(codex_runner, "STARTUP_RETRY_WINDOW_SECONDS", 0.0)
        binary, script, received = fake_codex
        script({"errors": {"account/read": [ROUTING]}})
        result = await go(binary, policy, Recorder())
        assert result.error == UNREACHABLE["zh"]
        assert len(sent(received(), "initialize")) == 1

    async def test_cancel_while_starting_up(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"hang": ["account/read"]})
        cancel = asyncio.Event()
        cancel.set()
        result = await go(binary, policy, Recorder(), cancel=cancel)
        assert result.interrupted and not result.ok and not result.timed_out
        assert sent(received(), "turn/start") == []

    async def test_cancel_while_waiting_to_retry(self, fake_codex, policy, monkeypatch):
        monkeypatch.setattr(codex_runner, "STARTUP_RETRY_WAITS", (60.0, 60.0))
        binary, script, received = fake_codex
        script({"errors": {"account/read": [ROUTING]}})
        cancel = asyncio.Event()
        cancel.set()
        result = await go(binary, policy, Recorder(), cancel=cancel)
        assert result.interrupted and len(sent(received(), "initialize")) == 1

    async def test_overall_timeout_covers_startup(self, fake_codex, policy):
        binary, script, _ = fake_codex
        script({"hang": ["account/read"]})
        result = await go(binary, policy, Recorder(), timeout=0.1)
        assert result.timed_out and not result.ok and "超过" in result.error


class _DeadClient:
    """一起来就没了的 app-server：握手那一下就断。``returncode`` 是它怎么收场的。"""

    stderr_tail = ""

    def __init__(self, returncode: int) -> None:
        self.returncode = returncode
        self.inbox: asyncio.Queue = asyncio.Queue()

    async def initialize(self):
        raise codex_runner.CodexClosed("codex app-server 退出了")

    async def close(self) -> None:
        return None


async def _dead_client(returncode: int) -> _DeadClient:
    return _DeadClient(returncode)


# ── 接口配置 ────────────────────────────────────────────


class FixedLogin(CodexLogin):
    def __init__(self, value):
        super().__init__("codex")
        self.value = value

    def _probe(self):
        return self.value


class TestProviders:
    def test_codex_row_shows_login(self):
        reg = ProviderRegistry(None, MemoryKeys(), codex_login=FixedLogin("chatgpt"))
        view = reg.get(CODEX).view()
        assert view["kind"] == "codex" and view["login"] == "chatgpt"
        assert view["configured"] and view["key_optional"] and not view["needs_key"]
        assert CODEX in [p.id for p in reg.available()]

    def test_not_logged_in_and_no_key(self):
        reg = ProviderRegistry(None, MemoryKeys(), codex_login=FixedLogin(None))
        assert not reg.get(CODEX).configured
        with pytest.raises(ProviderError, match="codex login"):
            reg.launch(CODEX)
        with pytest.raises(ProviderError, match="codex login"):
            reg.resolve_for_new_session(CODEX)

    def test_missing_cli(self):
        reg = ProviderRegistry(None, MemoryKeys(), codex_login=FixedLogin("missing"))
        with pytest.raises(ProviderError, match="找不到(能用的)? ?codex"):
            reg.launch(CODEX)

    def test_launch_uses_login_or_key(self):
        reg = ProviderRegistry(None, MemoryKeys(), codex_login=FixedLogin("chatgpt"))
        launch = reg.launch(CODEX)
        assert launch.env == {} and launch.model == reg.get(CODEX).model
        keyed = ProviderRegistry(None, MemoryKeys({CODEX: SECRET}), codex_login=FixedLogin(None)).launch(CODEX)
        assert keyed.env == {CODEX_KEY_ENV: SECRET}
        assert SECRET not in repr(keyed)

    def test_blocked_by_macos_is_not_reported_as_logged_out(self):
        # 被 macOS 拦着起不来：有没有 Key 都说「被拦了」，不让人去登录（登录也一样被拦）。
        for keys in (MemoryKeys(), MemoryKeys({CODEX: SECRET})):
            reg = ProviderRegistry(None, keys, codex_login=FixedLogin("blocked"))
            assert reg.get(CODEX).login == "blocked"
            with pytest.raises(ProviderError, match="被 macOS 拦住了") as caught:
                reg.launch(CODEX)
            assert str(caught.value) == CODEX_BLOCKED
        reg = ProviderRegistry(None, MemoryKeys(), codex_login=FixedLogin("blocked"))
        assert not reg.get(CODEX).configured
        with pytest.raises(ProviderError, match="被 macOS 拦住了"):
            reg.resolve_for_new_session(CODEX)

    def test_blocked_message_in_both_languages(self):
        provider = ProviderRegistry(None, MemoryKeys()).get(CODEX)
        english = localize_provider_error(CODEX_BLOCKED, "en")
        assert english.startswith("Codex was blocked by macOS") and "Terminal" in english
        assert localize_provider_error(CODEX_BLOCKED, "zh") == CODEX_BLOCKED
        # 任务失败那句不再套一层「Codex 出错了：」。
        assert describe_failure(provider, CODEX_BLOCKED) == CODEX_BLOCKED
        assert describe_failure(provider, english, "en") == english

    def test_only_a_kill_at_startup_on_macos_counts_as_blocked(self, monkeypatch):
        monkeypatch.setattr(providers_module, "_MACOS", True)
        assert codex_blocked(-9)
        assert codex_blocked(error=PermissionError(errno.EPERM, "Operation not permitted"))
        assert not codex_blocked(0) and not codex_blocked(1) and not codex_blocked(-15) and not codex_blocked(None)
        assert not codex_blocked(error=PermissionError(errno.EACCES, "Permission denied"))
        monkeypatch.setattr(providers_module, "_MACOS", False)
        assert not codex_blocked(-9)
        assert not codex_blocked(error=PermissionError(errno.EPERM, "Operation not permitted"))

    @pytest.mark.parametrize("how", ["killed", "eperm"])
    def test_login_probe_tells_blocked_from_logged_out(self, monkeypatch, tmp_path, how):
        binary = fake_cli(tmp_path / "bin" / "codex", "print('never runs')\n")
        monkeypatch.setattr(providers_module, "_MACOS", True)

        def run(argv, **_kwargs):
            if how == "eperm":
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return subprocess.CompletedProcess(argv, -9, b"", b"")

        monkeypatch.setattr(providers_module.subprocess, "run", run)
        assert CodexLogin(str(binary))._probe() == "blocked"
        # 别的系统上同样的收场不这么认：还是「没登录」。
        monkeypatch.setattr(providers_module, "_MACOS", False)
        assert CodexLogin(str(binary))._probe() is None

    def test_model_is_editable(self, tmp_path):
        reg = ProviderRegistry(tmp_path / "p.json", MemoryKeys(), codex_login=FixedLogin("chatgpt"))
        assert reg.update(CODEX, model="gpt-6-astra").model == "gpt-6-astra"
        with pytest.raises(ProviderError):
            reg.update(CODEX, base_url="https://x")

    def test_failure_messages(self):
        provider = ProviderRegistry(None, MemoryKeys()).get(CODEX)
        assert "额度" in describe_failure(provider, "limit reached（usageLimitExceeded）")
        assert "codex login" in describe_failure(provider, "401 Unauthorized（unauthorized）")
        assert describe_failure(provider, CODEX_NOT_LOGGED_IN) == CODEX_NOT_LOGGED_IN

    async def test_probe_checks_account_and_model(self, fake_codex):
        binary, script, _ = fake_codex
        script({"models": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True}]})
        reg = ProviderRegistry(None, MemoryKeys(), codex_login=FixedLogin("chatgpt"))
        ok, text = await codex_runner.probe_codex(reg.launch(CODEX), codex_bin=binary)
        assert ok and "ChatGPT" in text
        reg.update(CODEX, model="gpt-nope")
        ok, text = await codex_runner.probe_codex(reg.launch(CODEX), codex_bin=binary)
        assert not ok and "gpt-6.2-sol" in text


# ── 执行器分流 ──────────────────────────────────────────


class TestExecutorDispatch:
    async def test_codex_session_runs_on_codex_runner(self, store, workspace, workdir, monkeypatch):
        calls = []

        async def fake_codex_run(instruction, policy, **kwargs):
            calls.append(kwargs)
            return RunResult(ok=True, result_text="好了", session_id="thread-9")

        async def no_claude(*args, **kwargs):  # pragma: no cover - 走到这里就是分流错了
            raise AssertionError("Codex 会话不该走 Claude 的 runner")

        monkeypatch.setattr(codex_runner, "run_task", fake_codex_run)
        monkeypatch.setattr(executor_module, "run_task", no_claude)
        reg = ProviderRegistry(None, MemoryKeys(), codex_login=FixedLogin("chatgpt"))
        executor = TaskExecutor(store, allowed_dirs=[workspace], providers=reg, codex_bin="/x/codex")
        session = store.create_session(workdir, provider=CODEX)
        task = store.create(instruction="看看", workdir=workdir, caller_id="1000", session_id=session.id)
        await executor.run_once()
        await wait_status(store, task.id, TaskStatus.DONE)

        assert calls[0]["codex_bin"] == "/x/codex"
        assert calls[0]["launch"].provider.id == CODEX
        assert "env" not in calls[0] and "claude_bin" not in calls[0]
        assert store.get_session(session.id).claude_session_id == "thread-9", "thread id 存起来下一轮续"

        task2 = store.create(instruction="接着", workdir=workdir, caller_id="1000", session_id=session.id)
        await executor.run_once()
        await wait_status(store, task2.id, TaskStatus.DONE)
        assert calls[1]["resume_session"] == "thread-9"


# ── 真机冒烟（默认跳过）────────────────────────────────


@pytest.mark.skipif(os.environ.get("CODEX_LIVE") != "1" or not shutil.which("codex"),
                    reason="真机冒烟：CODEX_LIVE=1 且装了 codex 才跑（会用本机登录的账号，花一点额度）")
async def test_live_codex_says_hi(tmp_path):
    work = tmp_path / "live"
    work.mkdir()
    pol = ExecutionPolicy(workdir=work.resolve(), allowed_dirs=(work.resolve(),))
    rec = Recorder(Decision(allow=False))
    result = await asyncio.wait_for(
        run_task("只回答一个字：好。不要运行任何命令。", pol, decide=rec.decide, on_event=rec.on_event),
        timeout=180,
    )
    assert result.ok, result.error
    assert result.session_id and result.result_text.strip()


# ── 选模型和强度（2026-11-14）──────────────────────────


class TestModelAndEffort:
    async def test_effort_goes_into_turn_start(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"turns": [[message("好了")]]})
        result = await go(binary, policy, Recorder(), task_model="gpt-6-sol", effort="ultra")
        assert result.ok
        turn = sent(received(), "turn/start")[0]
        assert turn["model"] == "gpt-6-sol" and turn["effort"] == "ultra"

    async def test_no_effort_no_field(self, fake_codex, policy):
        binary, script, received = fake_codex
        script({"turns": [[message("好了")]]})
        await go(binary, policy, Recorder())
        assert "effort" not in sent(received(), "turn/start")[0]

    async def test_list_models_from_app_server(self, fake_codex):
        binary, script, _ = fake_codex
        script({"models": [{"id": "gpt-a", "model": "gpt-a", "isDefault": True, "hidden": False,
                            "displayName": "A", "defaultReasoningEffort": "low",
                            "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": ""}]}]})
        reg = ProviderRegistry(None, MemoryKeys(), codex_login=FixedLogin("chatgpt"))
        rows = await codex_runner.list_codex_models(reg.launch(CODEX), codex_bin=binary)
        assert [r["id"] for r in rows] == ["gpt-a"]
