"""跨测试文件共享的 fixture。

`test_executor_decisions.py` 需要在"参数真的传到 argv 里"这一层做断言——
比如协议提示词有没有被传进 ``--append-system-prompt``。这正是
`test_executor.py` 里的 ``stub_run`` 测不出来的：那个 fixture 直接替换掉
``run_task`` 本身，完全跳过了 ``build_claude_command`` 的参数拼装，
extra_system_prompt 漏传这种 bug 在那种写法下全绿也测不出来。

所以这里的假 claude（``fake_claude``）自己调用真正的 ``build_claude_command``
去拼 argv、记录关键字段，只是不真的起子进程——这样"参数有没有传到位"和
"最终产生了什么 argv"都能被断言到，同时不依赖机器上装没装 claude。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from task_server import executor as executor_module
from task_server.executor import TaskExecutor
from task_server.policy import ExecutionPolicy, build_claude_command
from task_server.runner import RunResult, extract_confirmation, strip_confirmation
from task_server.runtime_state import PlanMode
from task_server.store import TaskStore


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


@dataclass
class _FakeClaude:
    """顶替 ``run_task`` 的假 claude。

    ``result`` 是下一次调用要返回的原始文本（模拟 claude 的最终输出），
    可写；另外三个是只读的、取自最后一次调用实际拼出的 argv，用来断言
    "执行器真的把这些东西传下去了"，而不是"常量本身长什么样"（后者已经
    在 test_policy.py / test_runner_markers.py 里测过，这里重复断言等于
    什么都没测）。

    ``run_result`` 设了就原样返回，压过 ``result``。光靠文本只造得出
    "成功"和"请求授权"两种结局，而超时、非零退出、``is_error`` 这三条
    失败路径恰恰是最容易被上层伪装成"计划好了"的（它们的 result_text
    是空串或半截文本），没有这个口子就测不到。
    """

    result: str = "好了"
    run_result: RunResult | None = None
    last_instruction: str | None = field(default=None, init=False)
    last_allowed_tools: tuple[str, ...] = field(default=(), init=False)
    last_system_prompt: str = field(default="", init=False)

    async def run(
        self,
        instruction: str,
        policy: ExecutionPolicy,
        *,
        claude_bin: str = "claude",
        timeout: float = 900,
        resume_session: str | None = None,
        extra_system_prompt: str = "",
        on_event=None,
    ) -> RunResult:
        # 走真正的 build_claude_command，而不是自己拼一份假的——否则
        # "extra_system_prompt 有没有被拼进 argv" 这条链路本身就测不到。
        # claude_bin 故意不经过 resolve_claude_binary：测试机器不一定装了
        # claude，这里只关心 argv 的形状，不关心可执行文件是否存在。
        argv = build_claude_command(
            instruction,
            policy,
            claude_bin=claude_bin,
            resume_session=resume_session,
            extra_system_prompt=extra_system_prompt,
        )
        self.last_instruction = instruction
        self.last_allowed_tools = tuple(
            argv[argv.index("--allowedTools") + 1].split(",")
        )
        self.last_system_prompt = argv[argv.index("--append-system-prompt") + 1]

        if self.run_result is not None:
            return self.run_result

        text = self.result
        confirmation = extract_confirmation(text)
        if confirmation:
            return RunResult(
                ok=False,
                result_text=strip_confirmation(text),
                session_id="fake-session",
                needs_confirmation=confirmation,
            )
        return RunResult(ok=True, result_text=text, session_id="fake-session")


@pytest.fixture
def fake_claude() -> _FakeClaude:
    return _FakeClaude()


@pytest.fixture
def executor(store, workspace, fake_claude, monkeypatch):
    """接了假 claude 的执行器，plan_mode 默认关闭，测试里按需 ``.set(True)``。"""

    async def fake_run_task(instruction, policy, **kwargs):
        return await fake_claude.run(instruction, policy, **kwargs)

    monkeypatch.setattr(executor_module, "run_task", fake_run_task)

    return TaskExecutor(
        store,
        allowed_dirs=[workspace],
        claude_bin="claude",
        timeout_seconds=60,
        plan_mode=PlanMode(),
    )
