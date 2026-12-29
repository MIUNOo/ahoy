# SPDX-License-Identifier: AGPL-3.0-only
"""OpenAI Codex 执行器（2026-11-14，第二期，docs/2026-11-14-接入Codex.md）。

和 :mod:`task_server.runner` 同一个契约（``run_task`` → :class:`RunResult`，事件经
``on_event`` 推出去），只是背后换成 ``codex app-server``：一条 stdio 上的 JSON-RPC
（JSONL，消息里不带 ``"jsonrpc"`` 字段）。选它而不是 ``codex exec --json`` 的理由只有
一个，和 M2 选 Agent SDK 一样——**权限按钮必达**：app-server 在执行命令 / 落补丁之前
发一条 server→client 请求（``item/commandExecution/requestApproval`` /
``item/fileChange/requestApproval``），我们不答它就停在那里；``exec`` 只能事先定死
策略，中途没法问人。续跑靠 ``thread/resume``（thread id 存在会话的
``claude_session_id`` 列里——列名是历史包袱，存的是「这条 agent 对话的 id」，会话钉死
在一家接口上，两种 id 不会混）。

实测记录（2026-11-14，codex-cli 0.160.0，ChatGPT Plus 账号，scratchpad 里的临时目录）：

- 握手：``initialize``（clientInfo）→ 回 userAgent / codexHome → 发 ``initialized`` 通知。
- ``approvalPolicy: "untrusted"`` 下**每条命令都先问**（连 ``ls`` 也问），每个补丁也问；
  ``item/started`` 一定先于对应的 requestApproval 到（同一条 stdout，有序）。补丁
  在我们答 accept **之后**才落盘——所以在 ``item/started`` 时拍「之前」快照是准的。
- 批准过的命令**不进沙箱**（只读沙箱里批准 ``touch b.txt`` 照样建出了文件）——和
  Claude Code 批准 Bash 之后一样。所以真正的闸门是我们的审批回调，见
  :meth:`_CodexTurnRunner._on_command_approval`。
- 命令文本是 ``/bin/zsh -lc 'git status'`` 这种外壳包着的，``commandActions`` 里有
  Codex 自己的解析（read / listFiles / search / unknown）。
- ``availableDecisions`` 里不列 ``decline``，但答 ``decline`` 有效（item 落 ``declined``）。
- 用户的 ``~/.codex/config.toml`` 可能把审批交给自动审查（``approvals_reviewer =
  "guardian_subagent"``）——每个 thread 显式传 ``approvalsReviewer: "user"``，否则
  按钮永远不会响。
- 模型名不认时：``error`` 通知 + ``turn/completed``（``status: failed``），
  ``error.message`` 是一段 JSON 字符串，里面 ``error.message`` 才是人话。
- 没看到 app-server 自己起 thread 名字（``thread/name/updated`` 没来过），标题仍用首条指令。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from .agent_images import AgentImageSender, ImageSink
from .diffs import DiffTracker, FileDiff, SensitiveRules
from .i18n import LANG_ZH, is_en, t
from .logredact import said
from .images import StoredImage
from . import osproc, winshell
from .policy import ExecutionPolicy, find_red_lines, path_allowed
from .providers import (
    CODEX_KEY_ENV,
    CODEX_MISSING,
    CODEX_NOT_LOGGED_IN,
    Launch,
    codex_blocked,
    codex_blocked_text,
    resolve_codex_bin,
)
from .runner import (
    CANCEL_GRACE_SECONDS,
    KIND_CHOICE,
    KIND_CONFIRM,
    KIND_PLAN,
    MAX_CHOICE_OPTIONS,
    PLAN_TOOL,
    ClaudeNotFound,
    Decider,
    Decision,
    DiffSink,
    EventSink,
    RunResult,
    ToolRequest,
    _PermissionBridge,
    _truncate,
    red_line_text,
    timeout_text,
    describe_request,
)

log = structlog.get_logger(__name__)

# 一行 JSON 的上限。``aggregatedOutput`` 可能是几 MB 的命令输出。
LINE_LIMIT = 64 * 1024 * 1024
# 握手 / 普通请求最多等多久（不含 turn 本身——turn 是靠通知推进的）。
RPC_TIMEOUT_SECONDS = 60.0
# 收尾时等子进程自己退出的时间，到了就 terminate / kill。
SHUTDOWN_GRACE_SECONDS = 3.0
# 主循环多久醒一次看看打断 / 超时。
TICK_SECONDS = 0.25
# 自带 API Key 时给 codex 配的 model_provider 名字（-c 覆盖，不写 ~/.codex/config.toml）。
KEY_PROVIDER_ID = "speech2agent_openai"

# 给 Codex 的开发者指令：和 policy.EXTRA_SYSTEM_PROMPT 同一个意思，只把「用 Write / Edit
# 写文件」换成 Codex 的说法（apply_patch）。最后那条「两三句中文总结」是播报稿的来源。
CODEX_SYSTEM_PROMPT = """\
你正在被一个电话语音系统调度执行任务，用户不在电脑前，看不到屏幕。

- 只在授权目录内工作，不要访问目录之外的任何路径。
- 需要权限的命令**照常发起**，系统会替你征求用户同意再继续；不要为了绕开
  权限而换一条更隐蔽的路子，也不要停下来用文字请求授权。
- 被拒绝时如实说明做不到，或者换一个不需要该权限的办法。
- 新建、修改文件内容一律用 apply_patch，不要用 shell 的 touch、echo >、printf >>、
  cat >/heredoc、sed -i、tee 等写文件；shell 只用来运行程序和查看信息。
- 任务完成后，用两三句中文总结你做了什么。这段话会被念给用户听，
  所以不要念代码、完整路径或长列表，说人话。
"""

# 英文那一份（2026-11-28，英文支持）：和 policy.EXTRA_SYSTEM_PROMPT_EN 同一个意思。
CODEX_SYSTEM_PROMPT_EN = """\
You are being driven by a phone-style voice system. The user is away from the computer and cannot see the screen.

- Work only inside the authorised directories; never touch any path outside them.
- Run permission-requiring commands **as usual** — the system will ask the user for consent and then let you continue.
  Don't look for a sneakier route around a permission, and don't stop to ask for permission in text.
- If something is denied, say plainly that you can't do it, or use an approach that doesn't need that permission.
- Create or modify files only with apply_patch — never with shell touch, echo >, printf >>, cat >/heredoc, sed -i,
  tee and the like. Use the shell only to run programs and inspect things.
- Always reply to the user in English, even if some system notes are written in Chinese.
- When the task is done, summarise what you did in two or three short sentences of plain spoken English. It will be
  read aloud to the user, so don't read out code, full paths or long lists — talk like a person.
"""

# plan 模式（Claude 那边是 permission_mode="plan" + ExitPlanMode）：Codex 的 plan
# 协作模式还是实验接口，这里用稳定的办法模拟——第一回合只读沙箱 + 这段话，交上来的
# 最后一条消息当计划，问用户（KIND_PLAN），批了再开第二回合动手。
PLAN_PREFACE = """\
【计划模式】这一步只调研、不动手：可以读文件、运行只读的查看命令，但不要修改任何文件，
也不要运行有副作用的命令。最后用 markdown 写一份完整的实施计划作为你的回复，
写清楚要改哪些文件、怎么改、怎么验证。计划会先给用户过目，批准后才执行。"""

PLAN_APPROVED_PROMPT = "用户批准了你的计划。现在按计划开始执行，完成后照常用两三句中文总结。"

# Codex 自己解析出来、确定只读的几类命令（commandActions[].type）。全是这几类、路径都
# 在白名单里的命令自动放行——对应 Claude 那边白名单档的 Read / Grep / Glob / ls / cat。
READ_ONLY_ACTIONS = frozenset({"read", "listFiles", "search"})

# 命令里出现这些就不按白名单前缀自动放行（``git status && rm -rf x`` 不能因为开头是
# git status 就放掉），老老实实问人。
_SHELL_META = (";", "&", "|", ">", "<", "`", "$(", "\n")
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "fish"})


class CodexNotFound(ClaudeNotFound):
    """找不到 codex 可执行文件。继承 ClaudeNotFound：执行器同一条路收场。"""


class CodexRpcError(Exception):
    def __init__(self, method: str, error: dict[str, Any]) -> None:
        self.method = method
        self.error = error if isinstance(error, dict) else {"message": str(error)}
        super().__init__(f"{method}: {self.error.get('message') or self.error}")


class CodexClosed(Exception):
    """app-server 进程没了。"""


class _StartupFailed(Exception):
    """还没开始干活就知道做不了（没登录、没给对话 id）。``str()`` 就是给人看的那句。"""


class _StartupStopped(Exception):
    """还没开始干活，用户就打断了 / 总时限到了。"""


# 起 Codex 那几步（account/read、thread/resume、thread/start）里，Codex 自己连 OpenAI 的
# 服务器超时（2026-12-29，0.177.3 真机：「workspace routing discovery timed out」，约 15 秒）。
# 这时什么都还没跑，重来是安全的。**每次换一个新进程**：不知道 Codex 会不会把查失败的
# 结果记在进程里，真机上看到的恢复也都是新进程。
STARTUP_ATTEMPTS = 3
STARTUP_RETRY_WAITS = (1.0, 3.0)
# 起步已经花掉这么久就不再重来：别让人一直干等。
STARTUP_RETRY_WINDOW_SECONDS = 60.0

_TIMED_OUT = re.compile(r"tim(ed|e)[ _-]?out|deadline (has )?(elapsed|exceeded)", re.I)
# 带这些字样的不是网络慢：登录失效重来没用，MCP 服务器起得慢和 OpenAI 无关。
_NOT_NETWORK = re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|log(ged)?[ -]?(in|out)\b|\bmcp\b", re.I)


def network_timed_out(exc: BaseException) -> bool:
    """Codex 说它连 OpenAI 的服务器超时了（一时的网络问题，不是登录失效）。"""
    if not isinstance(exc, CodexRpcError):
        return False
    text = str(exc.error.get("message") or "")
    return bool(_TIMED_OUT.search(text)) and not _NOT_NETWORK.search(text)


# ── 小工具 ──────────────────────────────────────────────


def windows_review() -> bool:
    """命令审查按不按 Windows 的规矩来。单列一个函数：测试在 macOS / Linux 上也要走到那几条分支。"""
    return osproc.WINDOWS


def unwrap_shell(command: str, *, windows: bool | None = None) -> str:
    """``/bin/zsh -lc 'git status'`` → ``git status``。认不出外壳就原样返回。

    Windows 上外壳是 ``powershell -Command …`` / ``cmd /c …``，路径里是反斜杠，POSIX 的 shlex 拆不对：
    交给 :func:`winshell.unwrap`。
    """
    text = (command or "").strip()
    if windows_review() if windows is None else windows:
        return winshell.unwrap(text)
    try:
        argv = shlex.split(text)
    except ValueError:
        return text
    if len(argv) == 3 and Path(argv[0]).name in _SHELLS and argv[1] in ("-c", "-lc", "-cl"):
        return argv[2].strip()
    return text


def _bash_patterns(allowed_tools: tuple[str, ...]) -> list[tuple[str, bool]]:
    """``Bash(git status *)`` → (``git status``, 允许带参数)。"""
    out: list[tuple[str, bool]] = []
    for rule in allowed_tools:
        if not (rule.startswith("Bash(") and rule.endswith(")")):
            continue
        body = rule[5:-1].strip()
        if body.endswith(" *"):
            out.append((body[:-2].strip(), True))
        elif body and "*" not in body:
            out.append((body, False))
    return out


def safe_by_rules(command: str, allowed_tools: tuple[str, ...], *, windows: bool | None = None) -> bool:
    """这条命令是不是白名单档（``SAFE_TOOLS`` 里的 ``Bash(...)`` 规则）。

    比 Claude Code 自己的规则匹配更保守：带管道、重定向、``;``、``&&``、``$(…)`` 的一律
    不算（交给人）。Windows 上更严：PowerShell / cmd 的元字符不止这几个，所以反过来只放
    「只有字母数字和几个安全符号」的命令（:func:`winshell.plain`），其余都交给人。
    """
    text = command.strip()
    if not text or any(meta in text for meta in _SHELL_META):
        return False
    if (windows_review() if windows is None else windows) and not winshell.plain(text):
        return False
    for prefix, wildcard in _bash_patterns(allowed_tools):
        if text == prefix or (wildcard and text.startswith(prefix + " ")):
            return True
    return False


def error_text(error: Any, lang: str = LANG_ZH) -> str:
    """turn.error / error 通知里的那个对象 → 一句话（英文原文 + codexErrorInfo）。

    ``message`` 常常是一整段 JSON（``{"type":"error","error":{"message":…,"code":…}}``），
    取里面的 message 和 code；codexErrorInfo 附在括号里，providers.explain_codex_failure 靠它认。
    """
    if not isinstance(error, dict):
        return str(error or "")
    message = str(error.get("message") or "")
    code = ""
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        inner = json.loads(message)
        if isinstance(inner, dict):
            body = inner.get("error") if isinstance(inner.get("error"), dict) else inner
            message = str(body.get("message") or message)
            code = str(body.get("code") or "")
    info = error.get("codexErrorInfo")
    if isinstance(info, dict):
        name = next(iter(info), "")
        status = (info.get(name) or {}).get("httpStatusCode") if isinstance(info.get(name), dict) else None
        info_text = f"{name} {status}" if status else name
    else:
        info_text = str(info or "")
    tags = [t for t in (code, info_text) if t and t != "other"]
    details = error.get("additionalDetails")
    if isinstance(details, str) and details.strip() and details.strip() not in message:
        message = f"{message} {details.strip()}"
    if not tags:
        return message
    return f"{message} ({', '.join(tags)})" if is_en(lang) else f"{message}（{'，'.join(tags)}）"


def _content_text(content: Any) -> str:
    """MCP 工具结果的 content 块 → 文本。"""
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif block is not None:
                parts.append(json.dumps(block, ensure_ascii=False))
        return "\n".join(parts)
    if content is None:
        return ""
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def sandbox_policy(policy: ExecutionPolicy, *, read_only: bool) -> dict[str, Any]:
    """这一回合的沙箱：可写的只有目录白名单（工作目录 + ALLOWED_DIRS），不联网。

    注意它只管 Codex **不问就跑**的那些；``untrusted`` 下每条命令都会先问我们，批准过的
    不进沙箱（见文件头）。所以联网 = 用户批准了那条命令。
    """
    if read_only:
        return {"type": "readOnly", "networkAccess": False}
    roots: list[str] = []
    for root in [policy.workdir, *policy.dir_whitelist]:
        with contextlib.suppress(OSError, RuntimeError):
            text = str(Path(root).expanduser().resolve())
            if text not in roots:
                roots.append(text)
    return {
        "type": "workspaceWrite",
        "writableRoots": roots,
        "networkAccess": False,
        "excludeTmpdirEnvVar": False,
        "excludeSlashTmp": False,
    }


def launch_args(launch: Launch | None) -> list[str]:
    """``codex app-server`` 的参数。自带 Key 时配一个只在这个进程里生效的 model_provider。"""
    args = ["app-server"]
    if launch is not None and launch.env.get(CODEX_KEY_ENV):
        args += [
            "-c", f'model_provider="{KEY_PROVIDER_ID}"',
            "-c", (
                f'model_providers.{KEY_PROVIDER_ID}={{name="OpenAI (Ahoy)", '
                f'base_url="https://api.openai.com/v1", env_key="{CODEX_KEY_ENV}", '
                f'wire_api="responses"}}'
            ),
        ]
    return args


# ── JSON-RPC 客户端 ─────────────────────────────────────


class CodexClient:
    """``codex app-server`` 的 stdio JSON-RPC 客户端。

    通知和 server→client 请求**进同一条队列**，主循环按到达顺序处理——这样
    ``item/started``（里面有补丁要改哪些文件）一定先于它的审批请求被处理，「改之前」的
    快照才拍得到。
    """

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._proc = process
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self._stderr_tail = b""
        self._reader = asyncio.get_running_loop().create_task(self._read(), name="codex-read")
        self._stderr = asyncio.get_running_loop().create_task(self._drain(), name="codex-stderr")

    @classmethod
    async def spawn(
        cls, binary: str, args: list[str], *, cwd: Path, env: dict[str, str] | None = None
    ) -> CodexClient:
        merged = dict(os.environ)
        if env:
            merged.update(env)
        # 2026-11-15：npm / nvm 装的 codex 是 node 脚本，launchd 的 PATH 里没有 node。
        from .local_cli import BatchRefused, cli_env, refuse_batch

        merged = cli_env(binary, merged)
        try:
            # Windows：批处理（npm 的 codex.cmd）绝不执行——参数里有运行时才有的值（接口地址、模型名），
            # 经 cmd.exe 重新解析就是一条注入的路。正常情况下 resolve_codex_bin 给的已经是原生程序。
            refuse_batch(binary)
            process = await asyncio.create_subprocess_exec(
                binary, *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd),
                env=merged,
                limit=LINE_LIMIT,
            )
        except (FileNotFoundError, BatchRefused) as exc:
            raise CodexNotFound(CODEX_MISSING) from exc
        return cls(process)

    @property
    def stderr_tail(self) -> str:
        return self._stderr_tail.decode("utf-8", "replace")

    @property
    def returncode(self) -> int | None:
        """进程怎么收场的（``close()`` 之后才一定有）。负数 = 被信号杀的。"""
        return self._proc.returncode

    async def _drain(self) -> None:
        assert self._proc.stderr is not None
        with contextlib.suppress(Exception):
            async for line in self._proc.stderr:
                # 只留最后一小截给报错用；不进日志（里面可能有用户的路径、命令）。
                self._stderr_tail = (self._stderr_tail + line)[-4096:]

    async def _read(self) -> None:
        assert self._proc.stdout is not None
        try:
            async for raw in self._proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    log.debug("codex 输出了一行不是 JSON 的东西")
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" not in message and "id" in message:
                    future = self._pending.pop(message.get("id"), None)
                    if future is not None and not future.done():
                        if "error" in message:
                            future.set_exception(CodexRpcError("", message.get("error") or {}))
                        else:
                            future.set_result(message.get("result"))
                    continue
                await self.inbox.put(message)
        except Exception:  # pragma: no cover - 读管道本身出错
            log.warning("读 codex 输出失败", exc_info=True)
        finally:
            self.closed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(CodexClosed("codex app-server 退出了"))
            self._pending.clear()
            await self.inbox.put(None)

    async def _write(self, message: dict[str, Any]) -> None:
        if self.closed or self._proc.stdin is None:
            raise CodexClosed("codex app-server 已经退出")
        self._proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        try:
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise CodexClosed("codex app-server 已经退出") from exc

    async def request(self, method: str, params: dict[str, Any], *, timeout: float = RPC_TIMEOUT_SECONDS) -> Any:
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self._write({"id": request_id, "method": method, "params": params})
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except CodexRpcError as exc:
            raise CodexRpcError(method, exc.error) from None
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        await self._write(message)

    async def respond(self, request_id: Any, result: dict[str, Any]) -> None:
        with contextlib.suppress(CodexClosed):
            await self._write({"id": request_id, "result": result})

    async def respond_error(self, request_id: Any, code: int, message: str) -> None:
        with contextlib.suppress(CodexClosed):
            await self._write({"id": request_id, "error": {"code": code, "message": message}})

    async def initialize(self) -> dict[str, Any]:
        result = await self.request(
            "initialize",
            {
                "clientInfo": {"name": "speech2agent", "title": "Ahoy", "version": "1"},
                "capabilities": None,
            },
        )
        await self.notify("initialized")
        return result or {}

    async def close(self) -> None:
        proc = self._proc
        with contextlib.suppress(Exception):
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=SHUTDOWN_GRACE_SECONDS)
            except asyncio.TimeoutError:
                # Windows 上连它的子进程一起结束（npm 装的 codex 是 .cmd 垫片 → node），见 osproc。
                await asyncio.to_thread(osproc.terminate, proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=SHUTDOWN_GRACE_SECONDS)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
        for job in (self._reader, self._stderr):
            if not job.done():
                job.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job


# ── 一轮任务 ────────────────────────────────────────────


@dataclass(slots=True)
class _TurnOutcome:
    status: str = ""
    error: str | None = None
    final_text: str = ""
    turn_id: str | None = None


@dataclass(slots=True)
class _ItemState:
    """一个 item 在 started 时记下的东西（completed 时要用）。"""

    kind: str
    # fileChange：每个改动的 (合成的 tool_use_id, 工具名, 路径)
    changes: list[tuple[str, str, str]] = field(default_factory=list)
    command: str = ""
    cwd: str | None = None
    # fileChange 里是「删除文件」的那几个 tool_use_id（删除要问人）
    deletes: set[str] = field(default_factory=set)
    # 审批回调给出的拒绝理由（completed 时写进结果行）
    denied: str | None = None
    shown: bool = False


class _CodexTurnRunner:
    """一次 ``run_task`` 的全部状态。拆成类只是为了让事件处理的各个分支能共享它。"""

    def __init__(
        self,
        client: CodexClient,
        policy: ExecutionPolicy,
        *,
        bridge: _PermissionBridge,
        tracker: DiffTracker,
        rules: SensitiveRules,
        on_event: EventSink | None,
        save_diff: DiffSink | None,
        sender: AgentImageSender | None,
        state: RunResult,
        plan_mode: bool,
    ) -> None:
        self.client = client
        self.policy = policy
        self.bridge = bridge
        self.tracker = tracker
        self.rules = rules
        self.on_event = on_event
        self.save_diff = save_diff
        self.sender = sender
        self.state = state
        self.thread_id: str | None = None
        self.read_only = plan_mode
        self.items: dict[str, _ItemState] = {}
        self.usage: dict[str, Any] | None = None
        self.handlers: set[asyncio.Task] = set()
        self.last_error: str | None = None

    # ── 事件 ──

    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(kind, payload)

    def emit_diff(self, diff: FileDiff, kind: str = "file_diff") -> None:
        if diff.rows is not None and self.save_diff is not None:
            try:
                self.save_diff(diff.diff_id, diff.summary, diff.rows)
            except Exception:
                log.warning("存完整 diff 失败", exc_info=True)
                diff.summary["has_full"] = False
        if kind:
            self.emit(kind, diff.summary)

    def emit_changes(self) -> None:
        try:
            for diff in self.tracker.leftovers():
                self.emit_diff(diff)
            summary = self.tracker.summary()
        except Exception:
            log.warning("汇总本次改动失败", exc_info=True)
            return
        if summary is None:
            return
        payload, diffs = summary
        for diff in diffs:
            self.emit_diff(diff, kind="")
        self.emit("change_summary", payload)

    # ── 一个回合 ──

    async def run_turn(
        self,
        items: list[dict[str, Any]],
        *,
        cancel: asyncio.Event | None,
        deadline: Callable[[], bool],
        on_timeout: Callable[[], None],
        model: str | None,
        effort: str | None = None,
    ) -> _TurnOutcome:
        assert self.thread_id is not None
        params: dict[str, Any] = {
            "threadId": self.thread_id,
            "input": items,
            "cwd": str(self.policy.workdir),
            "approvalPolicy": "untrusted",
            "approvalsReviewer": "user",
            "sandboxPolicy": sandbox_policy(self.policy, read_only=self.read_only),
        }
        if model:
            params["model"] = model
        # 强度（2026-11-14）：turn/start 的 effort，「这一回合和之后的回合」都用它。
        # 不选就不带 = 跟着 Codex 自己对这个模型的默认（model/list 的 defaultReasoningEffort）。
        if effort:
            params["effort"] = effort
        outcome = _TurnOutcome()
        response = await self.client.request("turn/start", params)
        turn = (response or {}).get("turn") or {}
        outcome.turn_id = turn.get("id")

        interrupted_at: float | None = None

        async def interrupt() -> None:
            if outcome.turn_id is None:
                return
            try:
                await self.client.request(
                    "turn/interrupt",
                    {"threadId": self.thread_id, "turnId": outcome.turn_id},
                    timeout=10,
                )
            except (CodexRpcError, CodexClosed, asyncio.TimeoutError) as exc:
                log.warning("打断 Codex 这一回合失败", error=str(exc))

        while True:
            if interrupted_at is None:
                stop = False
                if cancel is not None and cancel.is_set():
                    log.info("用户打断，让 Codex 停在当前这一步")
                    self.state.interrupted = True
                    stop = True
                elif deadline():
                    on_timeout()
                    stop = True
                if stop:
                    interrupted_at = time.monotonic()
                    self._spawn(interrupt())
            elif time.monotonic() - interrupted_at > CANCEL_GRACE_SECONDS:
                log.warning("打断之后等不到收尾消息，直接断开", grace=CANCEL_GRACE_SECONDS)
                outcome.status = "interrupted"
                return outcome
            try:
                message = await asyncio.wait_for(self.client.inbox.get(), timeout=TICK_SECONDS)
            except asyncio.TimeoutError:
                continue
            if message is None:
                outcome.status = "failed"
                tail = self.client.stderr_tail.strip().splitlines()[-1:] or [""]
                outcome.error = t("codex_exited", self.bridge.lang, tail=tail[0][:200]).strip()
                return outcome
            method = message.get("method") or ""
            if "id" in message:
                self._spawn(self._on_server_request(message))
                continue
            params_in = message.get("params") or {}
            if method == "turn/completed":
                done = params_in.get("turn") or {}
                if outcome.turn_id and done.get("id") and done.get("id") != outcome.turn_id:
                    continue
                outcome.status = str(done.get("status") or "completed")
                if done.get("error"):
                    outcome.error = error_text(done.get("error"), self.bridge.lang)
                elif outcome.status == "failed":
                    outcome.error = self.last_error or t("codex_turn_failed", self.bridge.lang)
                return outcome
            await self._on_notification(method, params_in, outcome)

    def _spawn(self, coro) -> None:
        job = asyncio.get_running_loop().create_task(coro)
        self.handlers.add(job)
        job.add_done_callback(self.handlers.discard)

    async def drain_handlers(self) -> None:
        for job in list(self.handlers):
            job.cancel()
        for job in list(self.handlers):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job

    # ── 通知 ──

    async def _on_notification(self, method: str, params: dict[str, Any], outcome: _TurnOutcome) -> None:
        if method == "item/started":
            await self._item_started(params.get("item") or {})
        elif method == "item/completed":
            await self._item_completed(params.get("item") or {}, outcome)
        elif method == "thread/tokenUsage/updated":
            usage = (params.get("tokenUsage") or {}).get("total")
            if isinstance(usage, dict):
                self.usage = usage
        elif method == "error":
            text = error_text(params.get("error"), self.bridge.lang)
            if not params.get("willRetry"):
                self.last_error = text
            log.info("Codex 报错", will_retry=bool(params.get("willRetry")), error=text[:200])

    async def _item_started(self, item: dict[str, Any]) -> None:
        kind = item.get("type") or ""
        item_id = str(item.get("id") or "")
        if not item_id:
            return
        if kind == "commandExecution":
            command = unwrap_shell(str(item.get("command") or ""))
            cwd = item.get("cwd") if isinstance(item.get("cwd"), str) else None
            self.items[item_id] = _ItemState(kind, command=command, cwd=cwd, shown=True)
            self.emit("tool_use", {"tool_use_id": item_id, "name": "Bash", "input": {"command": command}})
        elif kind == "fileChange":
            entry = _ItemState(kind, shown=True)
            for index, change in enumerate(item.get("changes") or []):
                if not isinstance(change, dict) or not isinstance(change.get("path"), str):
                    continue
                path = change["path"]
                change_kind = (change.get("kind") or {}).get("type") or "update"
                use_id = f"{item_id}#{index}"
                name = "Write" if change_kind == "add" else "Edit"
                entry.changes.append((use_id, name, path))
                if change_kind == "delete":
                    entry.deletes.add(use_id)
                move = (change.get("kind") or {}).get("move_path")
                if isinstance(move, str) and move:
                    entry.changes.append((f"{use_id}m", "Write", move))
            self.items[item_id] = entry
            for use_id, name, path in entry.changes:
                # 「改之前」就在这一刻：补丁要等我们答了 accept 才落盘（见文件头实测）。
                self.tracker.before(use_id, name, {"file_path": path})
                if path not in self.state.changed_files:
                    self.state.changed_files.append(path)
                self.emit("tool_use", {"tool_use_id": use_id, "name": name, "input": {"file_path": path}})
        elif kind == "mcpToolCall":
            name = f"mcp__{item.get('server') or '?'}__{item.get('tool') or '?'}"
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            self.items[item_id] = _ItemState(kind, shown=True)
            self.emit("tool_use", {"tool_use_id": item_id, "name": name, "input": args})
        elif kind == "dynamicToolCall":
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            self.items[item_id] = _ItemState(kind, shown=True)
            self.emit("tool_use", {"tool_use_id": item_id, "name": str(item.get("tool") or "tool"), "input": args})
        elif kind == "collabAgentToolCall":
            self.items[item_id] = _ItemState(kind, shown=True)
            self.emit("tool_use", {
                "tool_use_id": item_id, "name": "Agent",
                "input": {"prompt": str(item.get("prompt") or item.get("tool") or "")},
            })

    async def _item_completed(self, item: dict[str, Any], outcome: _TurnOutcome) -> None:
        kind = item.get("type") or ""
        item_id = str(item.get("id") or "")
        entry = self.items.pop(item_id, None)
        if kind == "agentMessage":
            text = str(item.get("text") or "")
            if text.strip():
                self.emit("assistant_text", {"text": text})
                if item.get("phase") != "commentary" or not outcome.final_text:
                    outcome.final_text = text
        elif kind == "commandExecution":
            await self._command_completed(item_id, item, entry)
        elif kind == "fileChange":
            self._file_change_completed(item, entry)
        elif kind == "webSearch":
            query = str(item.get("query") or "")
            action = item.get("action") if isinstance(item.get("action"), dict) else {}
            if not query and action.get("type") == "openPage":
                query = str(action.get("url") or "")
            self.emit("tool_use", {"tool_use_id": item_id, "name": "WebSearch", "input": {"query": query}})
            self.emit("tool_result", {"tool_use_id": item_id, "is_error": False, "content": "", "truncated": False})
        elif kind == "imageView":
            path = str(item.get("path") or "")
            self.emit("tool_use", {"tool_use_id": item_id, "name": "Read", "input": {"file_path": path}})
            hidden = bool(path) and self.rules.matches(path)
            self.emit("tool_result", {"tool_use_id": item_id, "is_error": False, "content": "", "truncated": False})
            if self.sender is not None and path and not hidden:
                await self.sender.after_tool("Read", {"file_path": path})
        elif kind == "imageGeneration":
            saved = item.get("savedPath")
            if self.sender is not None and isinstance(saved, str) and saved:
                with contextlib.suppress(Exception):
                    await self.sender.send(Path(saved), origin="auto")
        elif kind == "mcpToolCall" or kind == "dynamicToolCall":
            if entry is None:
                return
            if kind == "mcpToolCall":
                error = item.get("error") if isinstance(item.get("error"), dict) else None
                result = item.get("result") if isinstance(item.get("result"), dict) else {}
                raw = error.get("message", "") if error else _content_text(result.get("content"))
                is_error = error is not None or item.get("status") == "failed"
            else:
                raw = _content_text(item.get("contentItems"))
                is_error = item.get("success") is False
            text, truncated = _truncate(str(raw), self.bridge.lang)
            self.emit("tool_result", {"tool_use_id": item_id, "is_error": is_error, "content": text, "truncated": truncated})
        elif kind == "collabAgentToolCall" and entry is not None:
            self.emit("tool_result", {
                "tool_use_id": item_id, "is_error": item.get("status") == "failed",
                "content": "", "truncated": False,
            })

    async def _command_completed(self, item_id: str, item: dict[str, Any], entry: _ItemState | None) -> None:
        status = str(item.get("status") or "")
        command = entry.command if entry else unwrap_shell(str(item.get("command") or ""))
        if entry is None:
            self.emit("tool_use", {"tool_use_id": item_id, "name": "Bash", "input": {"command": command}})
        output = item.get("aggregatedOutput") if isinstance(item.get("aggregatedOutput"), str) else ""
        exit_code = item.get("exitCode")
        ran = status in ("completed", "failed") and exit_code is not None
        if status == "declined":
            raw = (entry.denied if entry and entry.denied else "") or t("user_denied", self.bridge.lang)
        elif status == "completed":
            raw = output
        else:
            raw = f"Exit code {exit_code}\n{output}" if exit_code is not None else (output or t("command_unfinished", self.bridge.lang))
        ok = status == "completed"
        # 命令跑过（成功或退出码非 0）就比一次目录：改了一半也是改了。没跑的不比。
        try:
            if ran:
                await asyncio.to_thread(self.tracker.bash_after, item_id)
            else:
                self.tracker.bash_discard(item_id)
        except Exception:
            log.warning("算 Bash 改动失败", exc_info=True)
        text, truncated = _truncate(raw, self.bridge.lang)
        self.emit("tool_result", {"tool_use_id": item_id, "is_error": not ok, "content": text, "truncated": truncated})
        try:
            diffs = self.tracker.settle_bash(item_id, ok=True, content="") if ran else []
        except Exception:
            log.warning("算 Bash 改动失败", exc_info=True)
            diffs = []
        for diff in diffs:
            self.emit_diff(diff)
        if self.sender is not None and ok:
            await self.sender.after_tool("Bash", {"command": command, "cwd": entry.cwd if entry else None})

    def _file_change_completed(self, item: dict[str, Any], entry: _ItemState | None) -> None:
        if entry is None:
            return
        status = str(item.get("status") or "")
        ok = status == "completed"
        for use_id, _name, _path in entry.changes:
            if ok:
                self.tracker.after(use_id)
            diff = self.tracker.settle(use_id, ok=ok)
            if diff is not None:
                self.emit_diff(diff)
            if ok:
                content = t("file_updated", self.bridge.lang)
            elif status == "declined":
                content = entry.denied or t("user_denied_change", self.bridge.lang)
            else:
                content = t("patch_failed", self.bridge.lang)
            self.emit("tool_result", {
                "tool_use_id": use_id, "is_error": not ok, "content": content, "truncated": False,
            })

    # ── server → client 请求（审批）──

    async def _on_server_request(self, message: dict[str, Any]) -> None:
        method = message.get("method") or ""
        request_id = message.get("id")
        params = message.get("params") or {}
        try:
            if method == "item/commandExecution/requestApproval":
                decision = await self._on_command_approval(params)
                await self.client.respond(request_id, {"decision": decision})
            elif method == "item/fileChange/requestApproval":
                decision = await self._on_file_approval(params)
                await self.client.respond(request_id, {"decision": decision})
            elif method == "item/tool/requestUserInput":
                await self.client.respond(request_id, await self._on_user_input(params))
            elif method == "item/permissions/requestApproval":
                await self.client.respond(request_id, await self._on_permissions(params))
            elif method == "mcpServer/elicitation/request":
                await self.client.respond(request_id, await self._on_elicitation(params))
            elif method in ("applyPatchApproval", "execCommandApproval"):
                # v1 的老审批：我们只用 v2 的 thread API，不该来；来了就拒。
                await self.client.respond(request_id, {"decision": "denied"})
            else:
                await self.client.respond_error(request_id, -32601, f"speech2agent 不支持 {method}")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("处理 Codex 的请求失败，按拒绝回", method=method, exc_info=True)
            await self.client.respond_error(request_id, -32603, "speech2agent 处理失败")

    def _deny(self, item_id: str, reason: str) -> str:
        entry = self.items.get(item_id)
        if entry is not None:
            entry.denied = reason
        log.warning("Codex 的操作越界，直接拒绝", reason=reason)
        return "decline"

    async def _on_command_approval(self, params: dict[str, Any]) -> str:
        """一条命令要不要跑。三档和 Claude 那边一样：

        1. 红线（磁盘、关机、发包……）、cwd 出了白名单 → 直接拒，不问人，auto 也批不掉；
        2. Codex 解析出来全是只读动作（读 / 列目录 / 搜索、路径都在白名单里），或者命中
           ``SAFE_TOOLS`` 里的 ``Bash(...)`` 规则 → 自动放行；
        3. 其余 → 问人（``decide``），批了才跑。
        """
        item_id = str(params.get("itemId") or "")
        entry = self.items.get(item_id)
        windows = windows_review()
        raw_command = str(params.get("command") or (entry.command if entry else ""))
        command = unwrap_shell(raw_command, windows=windows)
        cwd = params.get("cwd") if isinstance(params.get("cwd"), str) else (entry.cwd if entry else None)
        whitelist = self.policy.dir_whitelist

        hits = find_red_lines(command, windows=windows)
        if windows:
            # 外壳本身的开关也要看（``powershell -EncodedCommand …`` 的红线在外壳那一层）。
            hits += [h for h in find_red_lines(raw_command, windows=True) if h not in hits]
        if hits:
            return self._deny(item_id, red_line_text(hits, self.bridge.lang))
        if cwd and not path_allowed(cwd, whitelist):
            return self._deny(item_id, t("outside_allowed", self.bridge.lang, path=cwd))

        kind = params.get("kind") or "command"
        network = params.get("networkApprovalContext") if isinstance(params.get("networkApprovalContext"), dict) else None
        actions = [a for a in params.get("commandActions") or [] if isinstance(a, dict)]
        auto = False
        if kind == "command" and network is None:
            # Codex 解析出来的路径里有出了白名单的（``cat ~/.ssh/id_rsa``）：哪怕命中
            # ``Bash(cat *)`` 也问人——比 Claude 那边（只看 cwd）严一点。
            paths = [a.get("path") for a in actions if isinstance(a.get("path"), str) and a.get("path")]
            base = cwd or str(self.policy.workdir)
            inside = all(
                path_allowed(p if os.path.isabs(p) else os.path.join(base, p), whitelist)
                for p in paths
            )
            read_only = bool(actions) and all(a.get("type") in READ_ONLY_ACTIONS for a in actions)
            if inside and windows:
                # Windows：Codex 对 PowerShell / cmd 命令「只读」的结论还没核实过，不采信；
                # 只有我们自己看得懂的简单命令才自动放行，其余都问人。
                auto = safe_by_rules(command, self.policy.allowed_tools, windows=True)
            elif inside:
                auto = read_only or safe_by_rules(command, self.policy.allowed_tools)
        if auto:
            await self._before_command(item_id, command)
            return "accept"

        if network is not None:
            host = str(network.get("host") or "")
            lang = self.bridge.lang
            description = (
                t("req_network", lang, host=host, command=command) if host
                else describe_request("Bash", {"command": command}, lang=lang)
            )
        elif kind == "writeStdin":
            description = t("req_stdin", self.bridge.lang, command=command)
        else:
            reason = params.get("reason") if isinstance(params.get("reason"), str) else ""
            description = describe_request("Bash", {"command": command}, reason or "", lang=self.bridge.lang)
        request = ToolRequest(
            kind=KIND_CONFIRM,
            tool_name="Bash",
            tool_use_id=item_id or None,
            description=description,
            input={"command": command},
        )
        decision = await self.bridge._ask(request)
        if not decision.allow:
            if entry is not None:
                entry.denied = decision.message or t("user_denied", self.bridge.lang)
            # interrupt=True（用户拒绝 / 打断 / 等人超时）= 这一回合到此为止。
            return "cancel" if decision.interrupt else "decline"
        await self._before_command(item_id, command)
        return "acceptForSession" if decision.remember else "accept"

    async def _before_command(self, item_id: str, command: str) -> None:
        """放行前一刻拍目录快照（人可能过了几分钟才按，这期间别人改的不算这条命令的）。"""
        if not command.strip():
            return
        try:
            await asyncio.to_thread(self.tracker.bash_before, item_id, command)
        except Exception:
            log.warning("记改动前快照失败", exc_info=True)

    async def _on_file_approval(self, params: dict[str, Any]) -> str:
        """一个补丁要不要落。对应 Claude 那边：Edit / Write 是白名单档（自动），目录白名单
        硬拒；删除文件 Claude 那边走 Bash 的 rm、要问人——这里也问。plan 模式一律不改。"""
        item_id = str(params.get("itemId") or "")
        entry = self.items.get(item_id)
        if entry is None:
            # 没见过 item/started（不该发生）：不知道它要改什么，不放。
            return self._deny(item_id, t("patch_unknown", self.bridge.lang))
        if self.read_only:
            entry.denied = t("plan_mode_readonly", self.bridge.lang)
            return "decline"
        whitelist = self.policy.dir_whitelist
        grant = params.get("grantRoot")
        if isinstance(grant, str) and grant and not path_allowed(grant, whitelist):
            return self._deny(item_id, t("outside_allowed", self.bridge.lang, path=grant))
        for _use_id, _name, path in entry.changes:
            if not path_allowed(path, whitelist):
                return self._deny(item_id, t("outside_allowed", self.bridge.lang, path=path))
        deletes = [path for use_id, _name, path in entry.changes if use_id in entry.deletes]
        if not deletes:
            return "accept"
        lang = self.bridge.lang
        names = (", " if is_en(lang) else "、").join(Path(p).name for p in deletes[:3])
        if len(deletes) > 3:
            description = t("req_delete_many", lang, names=names, count=len(deletes))
        else:
            description = t("req_delete" if len(deletes) == 1 else "req_delete_few", lang, names=names)
        request = ToolRequest(
            kind=KIND_CONFIRM,
            tool_name="Bash",
            tool_use_id=entry.changes[0][0],
            description=description,
            input={"command": "rm " + " ".join(shlex.quote(p) for p in deletes)},
        )
        decision = await self.bridge._ask(request)
        if not decision.allow:
            entry.denied = decision.message or t("user_denied_change", lang)
            return "cancel" if decision.interrupt else "decline"
        return "acceptForSession" if decision.remember else "accept"

    async def _on_user_input(self, params: dict[str, Any]) -> dict[str, Any]:
        """``request_user_input``（Codex 版的 AskUserQuestion）：逐个问，答案按题目 id 回。"""
        answers: dict[str, Any] = {}
        item_id = str(params.get("itemId") or "") or None
        for question in params.get("questions") or []:
            if not isinstance(question, dict):
                continue
            qid = str(question.get("id") or "")
            text = str(question.get("question") or question.get("header") or "").strip()
            labels = [
                str(o.get("label")) for o in question.get("options") or []
                if isinstance(o, dict) and o.get("label")
            ]
            if not qid or not text or len(labels) < 2 or question.get("isSecret"):
                continue
            request = ToolRequest(
                kind=KIND_CHOICE,
                tool_name="AskUserQuestion",
                tool_use_id=item_id,
                description=text,
                input={"question": text, "options": labels},
                question=text,
                options=tuple(labels[:MAX_CHOICE_OPTIONS]),
                dropped=max(0, len(labels) - MAX_CHOICE_OPTIONS),
            )
            decision = await self.bridge._ask(request)
            if decision.allow and decision.answer:
                answers[qid] = {"answers": [decision.answer]}
            elif decision.message and not decision.interrupt:
                # auto 模式：没人能答，把「你自己拿主意」当成回答交回去（同 AUTO_CHOICE_MESSAGE）。
                answers[qid] = {"answers": [decision.message]}
            else:
                break
        return {"answers": answers}

    async def _on_permissions(self, params: dict[str, Any]) -> dict[str, Any]:
        """额外权限（联网 / 多写一个目录）。只给联网，文件系统的一律不给（目录白名单是底线）。"""
        wanted = params.get("permissions") if isinstance(params.get("permissions"), dict) else {}
        network = wanted.get("network")
        if not network:
            return {"permissions": {}, "scope": "turn"}
        reason = params.get("reason") if isinstance(params.get("reason"), str) else ""
        request = ToolRequest(
            kind=KIND_CONFIRM,
            tool_name="Network",
            tool_use_id=str(params.get("itemId") or "") or None,
            description=(
                t("req_codex_network", self.bridge.lang, reason=reason) if reason
                else t("req_codex_network_bare", self.bridge.lang)
            ),
            input={"reason": reason},
        )
        decision = await self.bridge._ask(request)
        if not decision.allow:
            return {"permissions": {}, "scope": "turn"}
        return {"permissions": {"network": network}, "scope": "turn"}

    async def _on_elicitation(self, params: dict[str, Any]) -> dict[str, Any]:
        """MCP 服务器要用户点头（通常是「允许调用这个工具吗」）。表单类的答不了，拒。"""
        mode = params.get("mode")
        server = str(params.get("serverName") or "MCP")
        message = str(params.get("message") or "")
        if mode != "form":
            return {"action": "decline", "content": None, "_meta": None}
        schema = params.get("requestedSchema") if isinstance(params.get("requestedSchema"), dict) else {}
        if schema.get("properties"):
            return {"action": "decline", "content": None, "_meta": None}
        request = ToolRequest(
            kind=KIND_CONFIRM,
            tool_name=f"mcp__{server}",
            tool_use_id=None,
            description=(
                t("req_tool_fallback", self.bridge.lang, tool=server, fallback=message) if message
                else t("req_tool", self.bridge.lang, tool=server)
            ),
            input={"message": message},
        )
        decision = await self.bridge._ask(request)
        if not decision.allow:
            return {"action": "cancel" if decision.interrupt else "decline", "content": None, "_meta": None}
        return {"action": "accept", "content": {}, "_meta": None}


# ── 入口 ────────────────────────────────────────────────


async def run_task(
    instruction: str,
    policy: ExecutionPolicy,
    *,
    decide: Decider,
    timeout: float = 900,
    resume_session: str | None = None,
    plan_mode: bool = False,
    codex_bin: str | None = "codex",
    task_model: str | None = None,
    on_event: EventSink | None = None,
    cancel: asyncio.Event | None = None,
    preface: str | None = None,
    save_diff: DiffSink | None = None,
    sensitive: SensitiveRules | None = None,
    images: list[StoredImage] | None = None,
    agent_images: ImageSink | None = None,
    effort: str | None = None,
    launch: Launch | None = None,
    client_factory: Callable[..., Any] | None = None,
    lang: str = LANG_ZH,
) -> RunResult:
    """跑一条任务（Codex 版）。参数和 :func:`task_server.runner.run_task` 一一对应，多两个：

    - ``launch``：providers 给的这一轮怎么起（有 Key 时 env 里是 ``S2A_OPENAI_API_KEY``）；
    - ``client_factory``：测试用，换成假的 app-server。

    ``effort``（2026-11-14，选模型和强度）：这一轮的推理强度，原样放进 ``turn/start.effort``
    （值是 ``model/list`` 里那个模型的 ``supportedReasoningEfforts``）。

    ``resume_session`` 是上一轮存下的 Codex thread id。续不上（thread 被删了、换了 Key
    导致 provider 对不上）就开一条新的，日志里记一笔——总比这一轮直接失败强。只是连
    OpenAI 超时的不算续不上：重来几次，还不行这一轮就失败，对话留着下次接着用。

    ``lang``（2026-11-28）：``en`` 时开发者指令、批完计划那句、权限描述都换英文。
    """
    rules = sensitive or SensitiveRules()
    bridge = _PermissionBridge(decide, on_event, rules, lang)
    tracker = DiffTracker(policy.workdir, rules, lang=lang)
    state = RunResult(ok=False)
    started = time.monotonic()

    sender: AgentImageSender | None = None
    if agent_images is not None:
        roots: list[Path] = []
        for root in policy.dir_whitelist:
            with contextlib.suppress(OSError, RuntimeError):
                roots.append(root.expanduser().resolve())
        sender = AgentImageSender(
            sink=agent_images,
            on_event=on_event,
            allowed_roots=tuple(roots),
            workdir=policy.workdir,
            is_sensitive=rules.matches,
            lang=lang,
        )

    log.info(
        "启动 Codex",
        workdir=str(policy.workdir),
        resume=bool(resume_session),
        model=task_model,
        effort=effort,
        api_key=bool(launch and launch.env.get(CODEX_KEY_ENV)),
        plan=plan_mode,
        instruction=said(instruction, 120),
    )
    if on_event is not None:
        instruction_event: dict = {"text": instruction}
        if images:
            instruction_event["images"] = [image.ref() for image in images]
        on_event("user_instruction", instruction_event)

    def fail(message: str) -> RunResult:
        if on_event is not None:
            on_event("error", {"message": message})
        return RunResult(
            ok=False, session_id=state.session_id, changed_files=state.changed_files,
            error=message, duration_ms=int((time.monotonic() - started) * 1000),
        )

    if client_factory is None:
        binary = resolve_codex_bin(codex_bin)
        if binary is None:
            raise CodexNotFound(CODEX_MISSING)
        env = dict(launch.env) if launch is not None else {}

        async def client_factory() -> CodexClient:
            return await CodexClient.spawn(binary, launch_args(launch), cwd=policy.workdir, env=env)

    try:
        client = await client_factory()
    except CodexNotFound:
        raise
    except OSError as exc:
        if codex_blocked(error=exc):
            return fail(codex_blocked_text(lang))
        return fail(t("codex_start_failed", lang, error=exc))
    runner = _CodexTurnRunner(
        client, policy, bridge=bridge, tracker=tracker, rules=rules, on_event=on_event,
        save_diff=save_diff, sender=sender, state=state, plan_mode=plan_mode,
    )

    def over_time() -> bool:
        return time.monotonic() - started - bridge.waited_seconds > timeout

    def on_timeout() -> None:
        log.warning("执行超时，中断", timeout=timeout)
        state.timed_out = True

    async def stoppable(coro) -> Any:
        """起步阶段的等待：用户打断、总时限到了就不等了（回合里的由 run_turn 自己看）。"""
        job = asyncio.ensure_future(coro)
        try:
            while True:
                done, _ = await asyncio.wait({job}, timeout=TICK_SECONDS)
                if done:
                    return job.result()
                if cancel is not None and cancel.is_set():
                    log.info("Codex 还没起好，用户打断了")
                    state.interrupted = True
                    raise _StartupStopped
                if over_time():
                    on_timeout()
                    raise _StartupStopped
        finally:
            if not job.done():
                job.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job

    num_turns = 0
    outcome = _TurnOutcome()
    started_up = False  # 握手过了没有：没过就被杀，多半是 macOS 拦的；过了之后被杀是别的事

    async def open_thread() -> str:
        """握手、看登录、续上（或新开）对话，回对话 id。到这里为止什么都还没跑。"""
        nonlocal started_up
        started_up = False
        await client.initialize()
        started_up = True
        if not (launch and launch.env.get(CODEX_KEY_ENV)):
            account = await client.request("account/read", {"refreshToken": False})
            if isinstance(account, dict) and account.get("account") is None and account.get("requiresOpenaiAuth"):
                raise _StartupFailed(CODEX_NOT_LOGGED_IN)

        thread_params: dict[str, Any] = {
            "cwd": str(policy.workdir),
            "approvalPolicy": "untrusted",
            "approvalsReviewer": "user",
            "sandbox": "read-only" if plan_mode else "workspace-write",
            "developerInstructions": CODEX_SYSTEM_PROMPT_EN if is_en(lang) else CODEX_SYSTEM_PROMPT,
        }
        if task_model:
            thread_params["model"] = task_model
        thread: dict[str, Any] | None = None
        if resume_session:
            try:
                resumed = await client.request(
                    "thread/resume", {"threadId": resume_session, "excludeTurns": True, **thread_params}
                )
                thread = (resumed or {}).get("thread")
            except CodexRpcError as exc:
                if network_timed_out(exc):
                    # 对话还在，只是这会儿连不上：开新的等于把上下文悄悄丢了。
                    raise
                log.warning("续不上原来的 Codex 对话，开一条新的", error=str(exc)[:200])
        if thread is None:
            started_thread = await client.request("thread/start", thread_params)
            thread = (started_thread or {}).get("thread")
        thread_id = str((thread or {}).get("id") or "")
        if not thread_id:
            raise _StartupFailed(t("codex_no_thread", lang))
        return thread_id

    try:
        attempt = 1
        while True:
            try:
                runner.thread_id = await stoppable(open_thread())
                break
            except CodexRpcError as exc:
                if (
                    not network_timed_out(exc)
                    or attempt >= STARTUP_ATTEMPTS
                    or time.monotonic() - started > STARTUP_RETRY_WINDOW_SECONDS
                ):
                    raise
                log.warning("Codex 连 OpenAI 超时，换个进程重来", attempt=attempt, error=str(exc)[:300])
            await client.close()
            await stoppable(asyncio.sleep(STARTUP_RETRY_WAITS[attempt - 1]))
            attempt += 1
            client = await client_factory()
            runner.client = client
        state.session_id = runner.thread_id

        prompt = instruction
        if plan_mode:
            prompt = f"{PLAN_PREFACE}\n\n{prompt}"
        if preface:
            prompt = f"{preface}\n\n{prompt}"
        items: list[dict[str, Any]] = [{"type": "text", "text": prompt, "text_elements": []}]
        for image in images or []:
            if Path(image.path).exists():
                items.append({"type": "localImage", "path": str(image.path)})
            else:
                log.warning("有图片文件读不到，这句话不带它", image=image.id)

        outcome = await runner.run_turn(
            items, cancel=cancel, deadline=over_time, on_timeout=on_timeout, model=task_model,
            effort=effort,
        )
        num_turns += 1

        if (
            plan_mode
            and outcome.status == "completed"
            and outcome.final_text.strip()
            and not state.interrupted
            and not state.timed_out
        ):
            plan_text = outcome.final_text
            plan_id = f"plan-{outcome.turn_id or 'x'}"
            if on_event is not None:
                on_event("tool_use", {"tool_use_id": plan_id, "name": PLAN_TOOL, "input": {"plan": plan_text}})
            decision: Decision = await bridge._ask(
                ToolRequest(
                    kind=KIND_PLAN,
                    tool_name=PLAN_TOOL,
                    tool_use_id=plan_id,
                    description=describe_request(PLAN_TOOL, {}, lang=lang),
                    input={"plan": plan_text},
                    plan_text=plan_text,
                )
            )
            if on_event is not None:
                on_event("tool_result", {
                    "tool_use_id": plan_id, "is_error": not decision.allow,
                    "content": (
                        t("plan_approved_result", lang) if decision.allow
                        else (decision.message or t("plan_denied_result", lang))
                    ),
                    "truncated": False,
                })
            if decision.allow and not (cancel is not None and cancel.is_set()):
                runner.read_only = False
                outcome = await runner.run_turn(
                    [{"type": "text", "text": PLAN_APPROVED_PROMPT if not is_en(lang) else t("codex_plan_approved", lang), "text_elements": []}],
                    cancel=cancel, deadline=over_time, on_timeout=on_timeout, model=task_model,
                    effort=effort,
                )
                num_turns += 1
            elif not decision.allow:
                state.interrupted = True
    except asyncio.CancelledError:
        await runner.drain_handlers()
        await client.close()
        raise
    except _StartupStopped:
        outcome.status = "interrupted"
    except _StartupFailed as exc:
        await client.close()
        return fail(str(exc))
    except Exception as exc:  # 和 Claude 那边一样：什么错都收成一次失败，不把执行器掀翻
        log.warning("Codex 执行失败", error=str(exc)[:300], exc_info=not isinstance(
            exc, (CodexRpcError, CodexClosed, asyncio.TimeoutError, OSError)))
        await runner.drain_handlers()
        await client.close()
        runner.emit_changes()
        message = str(exc) or exc.__class__.__name__
        if network_timed_out(exc):
            message = t("codex_unreachable", lang)
        elif isinstance(exc, CodexClosed):
            tail = client.stderr_tail.strip().splitlines()[-1:] or [""]
            message = t("codex_exited", lang, tail=tail[0][:200]).strip()
            if not started_up and codex_blocked(getattr(client, "returncode", None)):
                message = codex_blocked_text(lang)
        return fail(message)

    await runner.drain_handlers()
    await client.close()
    runner.emit_changes()

    state.duration_ms = int((time.monotonic() - started) * 1000)
    state.cost_usd = None
    state.result_text = outcome.final_text
    if outcome.status == "interrupted":
        state.interrupted = True
    state.ok = outcome.status == "completed" and not state.timed_out
    if outcome.status == "failed":
        state.error = outcome.error or runner.last_error or t("codex_turn_failed", lang)
    if on_event is not None:
        payload: dict[str, Any] = {
            "is_error": outcome.status == "failed",
            "session_id": state.session_id,
            "duration_ms": state.duration_ms,
            "cost_usd": None,
            "num_turns": num_turns,
            "terminal_reason": outcome.status or None,
            "text": state.result_text if outcome.status != "failed" else (state.error or ""),
        }
        if runner.usage:
            payload["usage"] = {
                "input_tokens": runner.usage.get("inputTokens"),
                "cached_input_tokens": runner.usage.get("cachedInputTokens"),
                "output_tokens": runner.usage.get("outputTokens"),
            }
        on_event("result", payload)

    if state.timed_out:
        state.ok = False
        state.error = timeout_text(timeout, lang)
        return state
    log.info("Codex 执行结束", ok=state.ok, status=outcome.status, changed=len(state.changed_files))
    return state


# ── [测试] 按钮 ─────────────────────────────────────────

PROBE_TIMEOUT_SECONDS = 25.0


async def probe_codex(
    launch: Launch, *, codex_bin: str | None = "codex", client_factory: Callable[..., Any] | None = None
) -> tuple[bool, str]:
    """控制台的 [测试]：起一个 app-server，问账号（account/read）和模型列表（model/list），
    看配的模型在不在里面。**不发对话请求、不花额度**。"""
    started = time.monotonic()
    if client_factory is None:
        binary = resolve_codex_bin(codex_bin)
        if binary is None:
            return False, CODEX_MISSING
        env = dict(launch.env)

        async def client_factory() -> CodexClient:
            return await CodexClient.spawn(binary, launch_args(launch), cwd=Path.home(), env=env)

    try:
        client = await client_factory()
    except CodexNotFound:
        return False, CODEX_MISSING
    try:
        async def go() -> tuple[bool, str]:
            await client.initialize()
            account = await client.request("account/read", {"refreshToken": False})
            info = (account or {}).get("account") if isinstance(account, dict) else None
            if info is None and (account or {}).get("requiresOpenaiAuth"):
                return False, f"不通：{CODEX_NOT_LOGGED_IN}"
            who = "API Key" if (info or {}).get("type") == "apiKey" else "ChatGPT 账号"
            listing = await client.request("model/list", {"limit": 100})
            models = [m for m in (listing or {}).get("data") or [] if isinstance(m, dict)]
            ids = {str(m.get("id")) for m in models} | {str(m.get("model")) for m in models}
            ms = int((time.monotonic() - started) * 1000)
            model = launch.model
            if models and model and model not in ids:
                default = next((str(m.get("id")) for m in models if m.get("isDefault")), "")
                hint = f"，可以改成 {default}" if default else ""
                return False, f"不通：这个账号用不了模型 {model}{hint}"
            return True, f"通（{who}，{ms} 毫秒，模型 {model or '跟随 Codex 默认'}）"

        return await asyncio.wait_for(go(), timeout=PROBE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return False, f"不通：{PROBE_TIMEOUT_SECONDS:.0f} 秒没回应"
    except (CodexRpcError, CodexClosed, OSError) as exc:
        return False, f"不通：{str(exc)[:200]}"
    finally:
        await client.close()


# ── 模型列表（2026-11-14，选模型和强度）──────────────────

LIST_TIMEOUT_SECONDS = 25.0


async def list_codex_models(
    launch: Launch, *, codex_bin: str | None = "codex", client_factory: Callable[..., Any] | None = None
) -> list[dict[str, Any]]:
    """起一个 app-server，翻完 ``model/list``，回原样的 ``data``（每个模型带
    ``supportedReasoningEfforts`` / ``defaultReasoningEffort``，0.160.0 实测）。
    **不发对话请求、不花额度**。起不来 / 超时就抛（调用方退回内置列表）。"""
    if client_factory is None:
        binary = resolve_codex_bin(codex_bin)
        if binary is None:
            raise CodexNotFound(CODEX_MISSING)
        env = dict(launch.env)

        async def client_factory() -> CodexClient:
            return await CodexClient.spawn(binary, launch_args(launch), cwd=Path.home(), env=env)

    client = await client_factory()
    try:
        async def go() -> list[dict[str, Any]]:
            await client.initialize()
            models: list[dict[str, Any]] = []
            cursor: str | None = None
            for _ in range(10):  # 翻页兜个底：真有十页以上也够选了
                params: dict[str, Any] = {"limit": 100}
                if cursor:
                    params["cursor"] = cursor
                listing = await client.request("model/list", params)
                models.extend(m for m in (listing or {}).get("data") or [] if isinstance(m, dict))
                cursor = (listing or {}).get("nextCursor")
                if not cursor:
                    break
            return models

        return await asyncio.wait_for(go(), timeout=LIST_TIMEOUT_SECONDS)
    finally:
        await client.close()


__all__ = [
    "CODEX_SYSTEM_PROMPT",
    "CodexClient",
    "list_codex_models",
    "CodexNotFound",
    "error_text",
    "probe_codex",
    "run_task",
    "safe_by_rules",
    "sandbox_policy",
    "unwrap_shell",
]
