"""Claude Code headless 执行器。

把一条电话口令交给 ``claude -p``，边跑边解析它的 ``stream-json`` 事件流，
从中提取三样东西：

- **session_id** —— 任务因危险操作被卡住时，放行后靠它 ``--resume`` 续跑。
- **改动的文件** —— 从 Edit / Write 工具调用里收集，播报时用得上。
- **最终文本** —— 既是播报稿的原料，也是用户追问时的依据。

如果结果里出现 :data:`~task_server.policy.CONFIRM_MARKER`，说明 Claude 按约定
停下来请求授权，此时任务转入 ``needs_confirm`` 等待电话里的口头放行。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from .policy import (
    CHOICE_OPTION_MARKER,
    CHOICE_QUESTION_MARKER,
    CONFIRM_MARKER,
    PLAN_SUMMARY_MARKER,
    ExecutionPolicy,
    build_claude_command,
)

log = structlog.get_logger(__name__)

# stream-json 的单行可能很长（大段工具输出），远超 asyncio 默认的 64KB 上限。
STREAM_LINE_LIMIT = 16 * 1024 * 1024

# 会往文件里写东西的工具，用来收集改动清单。
_WRITING_TOOLS = frozenset({"Edit", "Write", "NotebookEdit", "MultiEdit"})

# 电话上按键选择的上限。再多用户也记不住，而且 1234 只有四个。
MAX_CHOICE_OPTIONS = 4

_ALL_MARKERS = (
    CONFIRM_MARKER,
    PLAN_SUMMARY_MARKER,
    CHOICE_QUESTION_MARKER,
    CHOICE_OPTION_MARKER,
)


@dataclass(frozen=True, slots=True)
class Choice:
    question: str
    options: tuple[str, ...]
    # 因为超过上限而没能给用户的选项数。必须能上报 —— 静默丢弃会让用户
    # 以为它没听懂自己的问题。
    dropped: int = 0


class ClaudeNotFound(Exception):
    """PATH 里找不到 claude 可执行文件。"""


@dataclass(slots=True)
class RunResult:
    ok: bool
    result_text: str = ""
    session_id: str | None = None
    changed_files: list[str] = field(default_factory=list)
    # 非 None 表示 Claude 请求授权某个危险操作，内容是它的说明
    needs_confirmation: str | None = None
    error: str | None = None
    timed_out: bool = False

    @property
    def is_blocked(self) -> bool:
        return self.needs_confirmation is not None


def resolve_claude_binary(claude_bin: str) -> str:
    """解析出 claude 的完整路径。

    Windows 上 ``claude`` 通常是 ``.cmd`` 包装脚本，而 asyncio 的
    ``create_subprocess_exec`` 不做 PATHEXT 查找，必须先自己解析。
    """
    if os.path.sep in claude_bin or (os.path.altsep and os.path.altsep in claude_bin):
        if Path(claude_bin).exists():
            return claude_bin
        raise ClaudeNotFound(f"指定的 claude 路径不存在：{claude_bin}")

    resolved = shutil.which(claude_bin)
    if not resolved:
        raise ClaudeNotFound(f"PATH 中找不到 {claude_bin!r}，请在 .env 里设置 CLAUDE_BIN")
    return resolved


class StreamJsonParser:
    """增量解析 ``claude -p --output-format stream-json`` 的事件流。"""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.changed_files: list[str] = []
        self.result_text: str = ""
        self.is_error: bool = False
        self.error_message: str | None = None

    def feed_line(self, line: str) -> dict | None:
        """吃一行，返回解析出的事件；不是合法 JSON 则返回 None。"""
        line = line.strip()
        if not line:
            return None
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # claude 偶尔会往 stdout 混入非 JSON 的告警行，跳过即可。
            log.debug("跳过非 JSON 输出", line=line[:200])
            return None
        if isinstance(event, dict):
            self._absorb(event)
            return event
        return None

    def _absorb(self, event: dict) -> None:
        if sid := event.get("session_id"):
            self.session_id = sid

        etype = event.get("type")
        if etype == "assistant":
            self._collect_changed_files(event)
        elif etype == "result":
            self.is_error = bool(event.get("is_error"))
            text = event.get("result")
            if isinstance(text, str):
                self.result_text = text
            if self.is_error:
                self.error_message = event.get("error") or self.result_text or "claude 返回错误"

    def _collect_changed_files(self, event: dict) -> None:
        message = event.get("message")
        if not isinstance(message, dict):
            return
        for block in message.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            if block.get("name") not in _WRITING_TOOLS:
                continue
            path = (block.get("input") or {}).get("file_path")
            if isinstance(path, str) and path not in self.changed_files:
                self.changed_files.append(path)


def extract_confirmation(text: str) -> str | None:
    """从最终输出里取出授权请求。没有则返回 None。"""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(CONFIRM_MARKER):
            request = stripped[len(CONFIRM_MARKER) :].strip()
            return request or "需要执行一项危险操作，但没有说明具体内容"
    return None


def strip_confirmation(text: str) -> str:
    """去掉授权请求那一行，剩下的才适合念给用户听。"""
    kept = [ln for ln in text.splitlines() if not ln.strip().startswith(CONFIRM_MARKER)]
    return "\n".join(kept).strip()


def _marker_value(line: str, marker: str) -> str | None:
    stripped = line.strip()
    if not stripped.startswith(marker):
        return None
    return stripped[len(marker) :].strip()


def extract_plan_summary(text: str) -> str | None:
    """取出计划摘要。没有则返回 None，调用方回退到 summarize。"""
    for line in text.splitlines():
        value = _marker_value(line, PLAN_SUMMARY_MARKER)
        if value:
            return value
    return None


def extract_choice(text: str) -> Choice | None:
    """取出多选问题。选项不足两个视为格式错误，返回 None。

    选项只从 ``NEEDS_CHOICE:`` **之后**开始收：正文里偶然出现的一行
    ``CHOICE:``（比如模型在解释这个格式本身）不该变成一个假选项——选项
    会被念给用户、能被按下，而且直接决定一条不可逆的分支。
    """
    question: str | None = None
    options: list[str] = []
    for line in text.splitlines():
        if question is None:
            question = _marker_value(line, CHOICE_QUESTION_MARKER) or None
            continue
        value = _marker_value(line, CHOICE_OPTION_MARKER)
        if value:
            options.append(value)

    if question is None or len(options) < 2:
        return None
    dropped = max(0, len(options) - MAX_CHOICE_OPTIONS)
    return Choice(question, tuple(options[:MAX_CHOICE_OPTIONS]), dropped)


def strip_markers(text: str) -> str:
    """去掉所有协议行，剩下的才适合念给用户听。"""
    kept = [
        ln
        for ln in text.splitlines()
        if not any(ln.strip().startswith(m) for m in _ALL_MARKERS)
    ]
    return "\n".join(kept).strip()


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """结束子进程，连同它拉起的整棵进程树。

    claude 是 node 的包装，底下还有孙进程。Windows 用 taskkill /T 收树；
    POSIX 靠创建时开的新进程组（见 run_task 的 start_new_session）整组发信号，
    只 SIGTERM 直接子进程会留下孤儿 node。
    """
    if proc.returncode is not None:
        return
    try:
        if os.name == "nt":
            await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return

    try:
        await asyncio.wait_for(proc.wait(), timeout=10)
    except asyncio.TimeoutError:
        try:
            if os.name == "nt":
                proc.kill()
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass


async def run_task(
    instruction: str,
    policy: ExecutionPolicy,
    *,
    claude_bin: str = "claude",
    timeout: float = 900,
    resume_session: str | None = None,
    extra_system_prompt: str = "",
    on_event: Callable[[dict], None] | None = None,
) -> RunResult:
    """跑一条任务，直到 claude 结束、超时或被要求授权。

    ``extra_system_prompt`` 透传给 :func:`build_claude_command`——它是
    plan / choice 协议提示词进入系统提示的唯一路径。调用方（executor）算出
    了提示词却不往这里传，模型就永远不知道要输出 ``PLAN_SUMMARY:`` 之类的
    标记，而这条断链在只 mock 掉更上层的单测里完全看不出来。
    """
    binary = resolve_claude_binary(claude_bin)
    argv = build_claude_command(
        instruction,
        policy,
        claude_bin=binary,
        resume_session=resume_session,
        extra_system_prompt=extra_system_prompt,
    )
    log.info(
        "启动 claude",
        workdir=str(policy.workdir),
        resume=bool(resume_session),
        instruction=instruction[:120],
    )

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(policy.workdir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=STREAM_LINE_LIMIT,
        # POSIX 上开新进程组，超时/取消时 _terminate 才能整组收掉
        start_new_session=(os.name != "nt"),
    )
    parser = StreamJsonParser()

    async def pump_stdout() -> None:
        assert proc.stdout is not None
        while True:
            try:
                raw = await proc.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError):
                # 单行超出缓冲上限：丢弃这一行继续，不让整个任务失败。
                log.warning("stream-json 单行超长，已跳过")
                continue
            if not raw:
                break
            event = parser.feed_line(raw.decode("utf-8", errors="replace"))
            if event is not None and on_event is not None:
                on_event(event)

    stdout_task = asyncio.create_task(pump_stdout())
    try:
        await asyncio.wait_for(asyncio.gather(stdout_task, proc.wait()), timeout=timeout)
    except asyncio.TimeoutError:
        stdout_task.cancel()
        await _terminate(proc)
        log.warning("claude 执行超时", timeout=timeout)
        return RunResult(
            ok=False,
            session_id=parser.session_id,
            changed_files=parser.changed_files,
            error=f"任务执行超过 {int(timeout)} 秒，已中止",
            timed_out=True,
        )
    finally:
        if not stdout_task.done():
            stdout_task.cancel()

    stderr_bytes = await proc.stderr.read() if proc.stderr else b""
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

    confirmation = extract_confirmation(parser.result_text)
    if confirmation:
        log.info("claude 请求授权", request=confirmation)
        return RunResult(
            ok=False,
            result_text=strip_confirmation(parser.result_text),
            session_id=parser.session_id,
            changed_files=parser.changed_files,
            needs_confirmation=confirmation,
        )

    if proc.returncode != 0 or parser.is_error:
        error = parser.error_message or stderr_text or f"claude 退出码 {proc.returncode}"
        log.warning("claude 执行失败", returncode=proc.returncode, error=error[:300])
        return RunResult(
            ok=False,
            result_text=parser.result_text,
            session_id=parser.session_id,
            changed_files=parser.changed_files,
            error=error,
        )

    log.info("claude 执行完成", changed=len(parser.changed_files))
    return RunResult(
        ok=True,
        result_text=parser.result_text,
        session_id=parser.session_id,
        changed_files=parser.changed_files,
    )
