# SPDX-License-Identifier: AGPL-3.0-only
"""跨测试文件共享的 fixture。

M2 之前这里有个 ``_FakeClaude``，它替掉 ``run_task`` 之后自己去调真正的
``build_claude_command``，为的是能断言"参数有没有真的传进 argv"。那条链路
（拼 argv → 起子进程 → 解析 stream-json）整个没了，所以假货也换了形状。

现在的 :class:`FakeAgent` 顶替 ``run_task``，模拟的是 **Agent SDK 的权限回调**：
它按脚本依次把 :class:`~task_server.runner.ToolRequest` 抛给执行器给的
``decide``，**并且真的 await**。这是关键——测试里那次 ``await`` 和线上模型
停在工具调用上等人是同一件事，只有这样才测得到"批准之后从阻塞点继续"，
而不是"批准之后又起了一轮"。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from task_server import i18n as i18n_module

# 先于别的模块：有些模块在导入时就把目录里的句子取成常量（progress.PROGRESS_IDLE、
# providers.CODEX_MISSING 旁边那几句……）。测试按 macOS 的说法断言，在 Windows 上跑也一样。
i18n_module.WINDOWS = False

from task_server import executor as executor_module  # noqa: E402
from task_server.executor import TaskExecutor
from task_server.policy import ExecutionPolicy
from task_server.runner import Decision, RunResult, ToolRequest
from task_server.runtime_state import AutoMode, PlanMode
from task_server.store import TaskStatus, TaskStore


@pytest.fixture(autouse=True)
def _macos_wording(monkeypatch):
    """目录里的句子按 macOS 的说法断言（「Mac」「Mac 控制台」）；在 Windows 上跑测试也一样。
    Windows 上换成「电脑」「Ahoy 窗口」的那一层由 test_i18n_catalogue.TestWindowsWording 单独开着测。"""
    monkeypatch.setattr(i18n_module, "WINDOWS", False)


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "projects"
    (root / "demo").mkdir(parents=True)
    return root


@pytest.fixture
def workdir(workspace):
    """白名单内的工作目录字符串——测试建任务时直接传这个。"""
    return str(workspace / "demo")


@pytest.fixture
def store(tmp_path):
    s = TaskStore(tmp_path / "tasks.db")
    yield s
    s.close()


def confirm_request(description: str = "执行命令 curl https://example.com") -> ToolRequest:
    return ToolRequest(
        kind="confirm",
        tool_name="Bash",
        tool_use_id="toolu_fake_1",
        description=description,
        input={"command": "curl https://example.com"},
    )


def choice_request(
    question: str = "用哪种语言？",
    options: tuple[str, ...] = ("Python", "Go"),
    dropped: int = 0,
) -> ToolRequest:
    return ToolRequest(
        kind="choice",
        tool_name="AskUserQuestion",
        tool_use_id="toolu_fake_2",
        description=question,
        input={"question": question},
        question=question,
        options=options,
        dropped=dropped,
    )


def plan_request(plan_text: str = "先读 README，再补一节安装步骤。") -> ToolRequest:
    return ToolRequest(
        kind="plan",
        tool_name="ExitPlanMode",
        tool_use_id="toolu_fake_3",
        description="执行刚才那份计划",
        input={"plan": plan_text},
        plan_text=plan_text,
    )


@dataclass
class FakeAgent:
    """顶替 ``run_task`` 的假 agent。

    ``requests`` 是这一轮里模型会撞上的权限点，按顺序抛给 ``decide`` 并**等**
    答复。``decisions`` 记下拿到的每个答复，测试据此断言"用户按的那个键真的
    到达了模型"——这正是 M2 要证明的事。
    """

    requests: list[ToolRequest] = field(default_factory=list)
    result: RunResult | None = None
    decisions: list[Decision] = field(default_factory=list, init=False)
    calls: list[dict[str, Any]] = field(default_factory=list, init=False)
    events: list[tuple[str, dict]] = field(default_factory=list, init=False)
    # run_task 被调用了几次。M2 的核心断言之一：不论中间停了几次，
    # 一个任务只跑一次，不再有"批准 → 新进程 --resume"那一轮。
    runs: int = field(default=0, init=False)
    # 打断（2026-09-28）：不为 None 时，权限点都过完之后模型「在干活」——一直
    # 等到它被置位（干完）或者 run_task 收到的 ``cancel`` 被置位（被打断）。
    work: asyncio.Event | None = None
    # 每一轮收到的 cancel / preface，测试据此断言「打断真的传到了 runner」。
    cancels: list[asyncio.Event | None] = field(default_factory=list, init=False)
    prefaces: list[str | None] = field(default_factory=list, init=False)
    # 每一轮收到的图片（2026-11-01）：没图时 executor 不传这个参数，记 None。
    images: list[list | None] = field(default_factory=list, init=False)
    # 每一轮拿到的「agent 发图」回调（2026-11-01 下半篇）：没会话 / 内存库时是 None。
    agent_image_sinks: list = field(default_factory=list, init=False)
    # 每一轮收到的 env（2026-11-05 多接口）：Claude 那条路 executor 不传，记 None。
    envs: list[dict | None] = field(default_factory=list, init=False)
    # 每一轮收到的 lang（2026-11-28 英文支持）：中文任务 executor 不传，记 None。
    langs: list[str | None] = field(default_factory=list, init=False)

    async def run(
        self,
        instruction: str,
        policy: ExecutionPolicy,
        *,
        decide,
        timeout: float = 900,
        resume_session: str | None = None,
        plan_mode: bool = False,
        claude_bin: str | None = None,
        task_model: str | None = None,
        on_event=None,
        cancel: asyncio.Event | None = None,
        preface: str | None = None,
        save_diff=None,
        sensitive=None,
        images=None,
        agent_images=None,
        env=None,
        effort=None,
        lang=None,
    ) -> RunResult:
        self.runs += 1
        self.envs.append(env)
        self.langs.append(lang)
        self.images.append(images)
        self.agent_image_sinks.append(agent_images)
        self.cancels.append(cancel)
        self.prefaces.append(preface)
        self.calls.append(
            {
                "instruction": instruction,
                "policy": policy,
                "timeout": timeout,
                "resume_session": resume_session,
                "plan_mode": plan_mode,
                "task_model": task_model,
                # 选模型和强度（2026-11-14）：没选时 executor 不传，记 None。
                "effort": effort,
            }
        )

        def emit(kind: str, payload: dict) -> None:
            self.events.append((kind, payload))
            if on_event is not None:
                on_event(kind, payload)

        emit("user_instruction", {"text": instruction})
        for request in list(self.requests):
            emit(
                "permission_request",
                {"kind": request.kind, "tool_name": request.tool_name},
            )
            decision = await decide(request)
            self.decisions.append(decision)
            emit("permission_decision", {"allow": decision.allow})
            if not decision.allow and decision.interrupt:
                return RunResult(
                    ok=True,
                    interrupted=True,
                    session_id="fake-session",
                    result_text="",
                )

        if self.work is not None:
            waits = [asyncio.ensure_future(self.work.wait())]
            if cancel is not None:
                waits.append(asyncio.ensure_future(cancel.wait()))
            _, rest = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            for job in rest:
                job.cancel()
            if cancel is not None and cancel.is_set():
                # 和真的 runner 一样：interrupt 之后收尾消息里带着 session_id
                return RunResult(ok=False, interrupted=True, session_id="fake-session")

        result = self.result or RunResult(
            ok=True, result_text="好了", session_id="fake-session"
        )
        emit("result", {"is_error": not result.ok, "text": result.result_text})
        return result


@pytest.fixture
def fake_agent() -> FakeAgent:
    return FakeAgent()


@pytest.fixture
def executor(store, workspace, fake_agent, monkeypatch):
    """接了假 agent 的执行器。plan/auto 默认关闭，测试里按需 ``.set(True)``。"""

    async def fake_run_task(instruction, policy, **kwargs):
        return await fake_agent.run(instruction, policy, **kwargs)

    monkeypatch.setattr(executor_module, "run_task", fake_run_task)

    return TaskExecutor(
        store,
        allowed_dirs=[Path(workspace)],
        claude_bin="claude",
        timeout_seconds=60,
        auto_mode=AutoMode(),
        plan_mode=PlanMode(),
        permission_timeout=5,
    )


async def wait_status(store: TaskStore, task_id: str, status: TaskStatus, timeout=2.0):
    """等任务走到某个状态。

    执行器现在会在一轮之内停下来等人，所以测试得先等它停稳、再按按钮——
    直接 approve 会撞上"现在没有在等决定"。
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        task = store.get(task_id)
        if task.status is status:
            return task
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"{task_id} 没能在 {timeout}s 内进入 {status}，当前是 {store.get(task_id).status}"
    )
