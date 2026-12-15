# SPDX-License-Identifier: AGPL-3.0-only
"""Claude Agent SDK 执行器。

M2 之前这里是「拉一个 ``claude -p`` 子进程 + 增量解析 stream-json」。现在换成
``claude_agent_sdk``，为的只有一件事：**权限按钮必达**。

原来的授权链路是四步猜测——模型愿不愿意按约定输出 ``NEEDS_CONFIRMATION:``、
我们能不能解析到、正则能不能从那句中文里猜对该放开哪个工具、``--resume``
起的新进程会不会在同一个地方以同样方式再试。四步每步都能掉链子，用户按下的
「批准」到不了 claude。

SDK 的 ``can_use_tool`` 回调把这四步压成零：工具名和完整入参由 SDK 结构化地
交到手上（不猜），``tool_use_id`` 精确对应这一次调用（不映射），回调返回
allow 之后**同一个进程从阻塞点继续**（不 resume）。

spike 实测记录（2026-09-05，claude-agent-sdk 0.2.152 / CLI 2.1.260）：

- ``ClaudeSDKClient`` 不带 prompt 连接、再用 ``client.query()`` 送指令，
  输入流会一直开着，``can_use_tool`` 才有机会被调用。用
  ``query(prompt=生成器)`` 的话 SDK 会在最后一条消息之后关掉输入流，
  回调根本等不到——除非有 hook 或 in-process MCP 撑着。我们有 PreToolUse
  hook（目录白名单），两条件都满足，但仍然用 client 写法，因为 plan 模式
  批准后要 ``set_permission_mode("default")``。
- ``context.title`` 恒为 None；``context.display_name`` 就是工具名；
  ``context.description`` 只有 Bash / Edit 有（是模型自己写的一句英文说明）。
  所以念给用户听的那句话得我们自己拼，见 :func:`describe_request`。
- plan 模式收尾的工具名是 **ExitPlanMode**，入参
  ``{"plan": "<计划全文 markdown>", "planFilePath": "~/.claude/plans/xxx.md"}``。
  放行后工具结果是 "User has approved your plan. You can now start coding."，
  模型在同一进程里接着干。
- ``AskUserQuestion`` 入参是 ``{"questions": [{question, header,
  options: [{label, description}], multiSelect}]}``，**一次可能问多个问题**。
  回填格式是 ``updated_input={"questions": <原样>, "answers": {问题原文: 选项label}}``。
- ``resume=<session_id>`` 续跑后 ``ResultMessage.session_id`` 还是同一个 id。
- ``ClaudeAgentOptions.model`` 显式给了值时会盖过被 resume 会话原本创建时钉
  的那个模型（CLI ``--model`` 帮助文本："Model for the current session"；
  官方文档也明确写了 ``--model``/``ANTHROPIC_MODEL`` 优先于 restored model）。
  这条线不指定就会跟着用户终端里的临时默认漂移——历史上出过一次：终端切到
  过 Fable 5.1，某条会话的 session id 被 resume 续用，从此那条会话的每一轮
  都在 Fable 上运行，不管 ``~/.claude/settings.json`` 后来写的是什么，任务
  全部失败在 "Fable 5.1 requires usage credits"。所以这里必须显式传
  ``model=``，见 ``config.task_model``。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from . import osproc
from .agent_images import (
    IMAGE_TOOL_PROMPT,  # noqa: F401  （老调用方、测试从这里取）
    image_tool_prompt,
    TOOL_FULL_NAME,
    TOOL_SERVER_NAME,
    AgentImageSender,
    ImageSink,
    build_image_tool,
)
from .diffs import (
    BASH_TOOLS,
    HIDDEN_TEXT,  # noqa: F401
    hidden_text,
    DiffTracker,
    FileDiff,
    SensitiveRules,
    redact_input,
    target_path,
)
from .images import StoredImage, content_blocks
from .i18n import LANG_ZH, RED_LINES_EN, is_en, t
from .logredact import said
from .policy import (
    PATH_TOOLS,
    WRITING_TOOLS,
    ExecutionPolicy,
    SHELL_TOOLS,
    find_red_lines,
    path_allowed,
    system_prompt_for,
)

log = structlog.get_logger(__name__)

# 电话上按键选择的上限。再多用户也记不住，而且 1234 只有四个。
MAX_CHOICE_OPTIONS = 4

# 工具结果落库时保留的字节数。一个 `cat` 可能几千行，全存进 SQLite 没有意义
# ——终端页要看全文的话去 Claude Code 自己的 jsonl 读。
TOOL_RESULT_MAX_CHARS = 4096

# 三种停顿的 kind，和 store 的 needs_* 状态、/pending-decision 的 kind 一一对应。
# 用户打断（``client.interrupt()``）之后最多再等多久收尾消息。CLI 停在当前
# 这一步一般不到一秒；等不到也不能把执行器吊住。
CANCEL_GRACE_SECONDS = 10.0

# 选了强度时同时设的环境变量（2026-11-14）：CLI 里它比 --effort 优先，见 run_task 的 effort。
EFFORT_ENV = "CLAUDE_CODE_EFFORT_LEVEL"

KIND_CONFIRM = "confirm"
KIND_CHOICE = "choice"
KIND_PLAN = "plan"

PLAN_TOOL = "ExitPlanMode"
ASK_TOOL = "AskUserQuestion"


class ClaudeNotFound(Exception):
    """找不到 claude 可执行文件。"""


@dataclass(frozen=True, slots=True)
class ToolRequest:
    """一次需要用户拍板的工具调用。

    ``tool_use_id`` 直接来自 SDK 的 ``ToolPermissionContext``——它就是「按钮对应
    哪一次调用」的答案，中间没有任何推断步骤。
    """

    kind: str
    tool_name: str
    tool_use_id: str | None
    # 念给用户听的一句话
    description: str
    input: dict[str, Any]
    # choice 专用
    question: str = ""
    options: tuple[str, ...] = ()
    # 因为超过按键上限而没能给用户的选项数。必须能上报——静默丢弃会让用户
    # 以为它没听懂自己的问题。
    dropped: int = 0
    # plan 专用：计划全文
    plan_text: str | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    """用户（或 auto 模式）对一次 ToolRequest 的答复。"""

    allow: bool
    # 拒绝时给模型看的理由。模型会读到它并改口，所以说清楚"为什么不行"。
    message: str = ""
    # True 表示直接掐掉这一轮而不是让模型继续找别的办法。用户拒绝（一步操作
    # 或整份计划）、30 分钟没人应答、按住打断都用它——拒绝即终止，换方法由
    # 用户开口（2026-09-29）。
    interrupt: bool = False
    # 「本会话总是允许」：把 SDK 给的 suggestion 回声过去
    remember: bool = False
    # choice 专用：用户选中的选项文本
    answer: str | None = None


Decider = Callable[[ToolRequest], Awaitable[Decision]]
EventSink = Callable[[str, dict[str, Any]], None]
# 存一份完整 diff：``(diff_id, 摘要, 完整行)``。transcript 里只走摘要，
# 完整的按需取（见 diffs 模块文件头）。
DiffSink = Callable[[str, dict[str, Any], list[Any]], None]


@dataclass(slots=True)
class RunResult:
    ok: bool
    result_text: str = ""
    session_id: str | None = None
    changed_files: list[str] = field(default_factory=list)
    error: str | None = None
    timed_out: bool = False
    # 由用户的一次 deny(interrupt=True) 掐掉的，不是失败
    interrupted: bool = False
    duration_ms: int = 0
    cost_usd: float | None = None


def resolve_cli_path(claude_bin: str | None) -> str | None:
    """解析 ``CLAUDE_BIN`` 成一个能交给 ``ClaudeAgentOptions.cli_path`` 的路径。

    SDK 的包里可能带一份 CLI（``claude_agent_sdk/_bundled/``），Ahoy 不用它、发行包里也没有它：
    要用的是用户自己装、自己登录过的那个 ``claude``。传空 = 不解析、交给 SDK 自己找（只有测试
    这么干；执行器传进来的从不为空，见 ``TaskExecutor.__init__``）。

    2026-11-15：``.env`` 里不用再写 ``CLAUDE_BIN`` 了——默认的 ``claude`` 交给
    :func:`task_server.local_cli.discover` 自动找（PATH、Homebrew、~/.local/bin、npm 全局、
    nvm、Claude 桌面版自带的…）。配了路径但找不到照样抛：静默换成别处的会让
    "我明明指定了另一个 CLI"变成一个查不出来的谜。
    """
    from . import winshim
    from .local_cli import LOCATOR, CliNotFound

    if not claude_bin:
        return None
    try:
        found = LOCATOR.find("claude", claude_bin)
    except CliNotFound as exc:
        raise ClaudeNotFound(str(exc)) from exc
    if found is None:
        raise ClaudeNotFound(claude_missing())
    if osproc.WINDOWS and winshim.is_batch(found.path):
        # 到不了这里（LOCATOR 给的永远是原生程序）；真到了也不把批处理交给 SDK——它会拒绝，
        # 用户看到的就是一大段英文。
        raise ClaudeNotFound(claude_missing())
    return found.path


CLAUDE_MISSING = (
    "这台 Mac 上找不到 claude 命令行：先装 Claude Code（curl -fsSL https://claude.ai/install.sh | bash），"
    "装好后在 Mac 控制台「…」›「AI 接口」里点「重新检测」"
)


def claude_missing(lang: str | None = None) -> str:
    """「找不到 claude」那句，按系统和语言。macOS 上的中文就是 :data:`CLAUDE_MISSING`。"""
    if osproc.WINDOWS:
        return t("claude_missing_windows", lang or "zh")
    return t("claude_missing", lang) if lang and is_en(lang) else CLAUDE_MISSING


def plain_sdk_error(exc: BaseException, lang: str | None = None) -> str:
    """SDK 抛出来的异常 → 给人看的那句。「找不到 / 不肯起命令行」换成怎么办；别的原样。"""
    text = str(exc) or exc.__class__.__name__
    if not osproc.WINDOWS:
        return text  # macOS 上照旧原样
    if exc.__class__.__name__ == "CLINotFoundError" or "Refusing to execute batch script" in text:
        return claude_missing(lang)
    return text


_URL_HOST = re.compile(r"https?://([^/\s'\"]+)", re.I)


def _hosts_in(text: str) -> list[str]:
    """从一段文本里取出所有 URL 的域名（去重、保序）。"""
    return list(dict.fromkeys(m.group(1) for m in _URL_HOST.finditer(text)))


def describe_request(
    tool_name: str, input_data: dict[str, Any], fallback: str = "", *, lang: str = LANG_ZH
) -> str:
    """把一次工具调用说成一句能念的中文。

    这句话会被念给电话那头的人听，他要靠它决定按 1 还是按 2，所以必须具体：
    「跑一条命令」等于什么都没说，「用 curl 访问 example.com」才是能判断的。

    **域名要单独说一遍。** 播报稿会过 ``summarize.to_speech``，而那里的 URL
    规则会把 ``https://example.com`` 整段压成「一个链接」——念摘要时这是对的
    （谁也不想听人念一串 query string），但用在权限确认上就毁了这句话的全部
    价值：用户听到的是"要访问一个链接，批准吗"。所以这里把不带协议头的域名
    再说一次，压缩规则不认它，它能活到 TTS 那头。实测踩过（e2e 第一单的
    prompt 就是"执行命令 curl -sS -i 一个链接"）。

    ``fallback`` 是 SDK 给的 ``context.description``（模型自己写的说明，
    通常是英文），只在我们拼不出更好的时候用。

    ``lang``（2026-11-28）：en 说英文（「run the command …」），别的照旧中文。
    """
    def _s(key: str) -> str:
        value = input_data.get(key)
        return value if isinstance(value, str) else ""

    if tool_name == "Bash":
        command = _s("command").strip()
        if command:
            hosts = _hosts_in(command)
            if hosts:
                joiner = ", " if is_en(lang) else "、"
                return t("req_bash_hosts", lang, command=command, hosts=joiner.join(hosts))
            return t("req_bash", lang, command=command)
    elif tool_name == "WebFetch":
        url = _s("url")
        if url:
            hosts = _hosts_in(url)
            return t("req_web", lang, host=hosts[0] if hosts else url)
    elif tool_name in WRITING_TOOLS:
        path = _s("file_path")
        if path:
            return t("req_write", lang, path=path)
    elif tool_name == PLAN_TOOL:
        return t("req_plan", lang)

    if fallback:
        return t("req_tool_fallback", lang, tool=tool_name, fallback=fallback)
    return t("req_tool", lang, tool=tool_name)


def _truncate(text: str, lang: str = LANG_ZH) -> tuple[str, bool]:
    if len(text) <= TOOL_RESULT_MAX_CHARS:
        return text, False
    return text[:TOOL_RESULT_MAX_CHARS] + t("truncated_mark", lang), True


def timeout_text(timeout: float, lang: str = LANG_ZH) -> str:
    """「任务执行超过 N 秒」。英文说分钟：这句会被念出来，「3600 seconds」不像人话。"""
    return t("task_timeout", lang, seconds=int(timeout), minutes=max(1, round(timeout / 60)))


def _as_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


class _PermissionBridge:
    """``can_use_tool`` 回调的实现：把一次工具调用变成一次「等人按按钮」。

    它自己不知道用户是怎么答复的——那是 executor 的事（落库、回拨、等 Future）。
    这里只负责把 SDK 的结构化请求翻译成 :class:`ToolRequest`，以及把
    :class:`Decision` 翻译回 SDK 的 PermissionResult。

    **等待时间要单独记账**：``waited_seconds`` 累计所有阻塞在人身上的时间，
    超时判定要把它减掉。等人不该算进任务超时——那是在等人，不是在跑。
    """

    def __init__(
        self,
        decide: Decider,
        on_event: EventSink | None,
        rules: SensitiveRules | None = None,
        lang: str = LANG_ZH,
    ) -> None:
        self._decide = decide
        # 权限描述说哪种话（2026-11-28）。
        self.lang = lang
        self._on_event = on_event
        # 敏感文件的入参（old/new_string、content）不进权限请求——那一帧会推到 App。
        self._rules = rules or SensitiveRules()
        self.waited_seconds: float = 0.0
        # 连接建立后由 run_task 填上。plan 被批准时要立刻用它把权限模式切回
        # default —— 放到消息循环里做会晚一拍（下一条消息到达才切），而模型
        # 批准后紧接着就开始动手。
        self.client: Any = None
        # 放行之后要做的事（run_task 填上）：Bash 要在这一刻重拍「命令跑之前」的
        # 目录快照——PreToolUse 在等人之前就来了，人可能过了几分钟才按。
        self.on_allow: Callable[[str, str | None], Awaitable[None]] | None = None

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(kind, payload)

    async def _ask(self, request: ToolRequest) -> Decision:
        self._emit(
            "permission_request",
            {
                "kind": request.kind,
                "tool_name": request.tool_name,
                "tool_use_id": request.tool_use_id,
                "description": request.description,
                "input": request.input,
                "options": list(request.options),
                "dropped": request.dropped,
            },
        )
        started = time.monotonic()
        try:
            decision = await self._decide(request)
        finally:
            self.waited_seconds += time.monotonic() - started
        self._emit(
            "permission_decision",
            {
                "tool_use_id": request.tool_use_id,
                "tool_name": request.tool_name,
                "allow": decision.allow,
                "message": decision.message,
                "answer": decision.answer,
                "remember": decision.remember,
            },
        )
        return decision

    async def __call__(self, tool_name: str, input_data: dict[str, Any], context: Any):
        from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

        if tool_name == ASK_TOOL:
            return await self._handle_questions(input_data, context)
        if tool_name == TOOL_FULL_NAME:
            # 发图给用户（2026-11-01）：它已经在 allowed_tools 里，正常到不了这里；万一
            # CLI 换了 MCP 工具的命名规则、白名单没对上，也别每发一张图就问用户一次。
            # 只认这一个全名，不放宽别的工具。
            return PermissionResultAllow(updated_input=input_data)

        kind = KIND_PLAN if tool_name == PLAN_TOOL else KIND_CONFIRM
        plan_text = input_data.get("plan") if kind == KIND_PLAN else None
        request = ToolRequest(
            kind=kind,
            tool_name=tool_name,
            tool_use_id=getattr(context, "tool_use_id", None),
            description=describe_request(
                tool_name, input_data, getattr(context, "description", None) or "", lang=self.lang
            ),
            # 只给人看的那一份；放行时回给 SDK 的仍是原始 input_data。
            input=redact_input(input_data, self._rules, self.lang),
            plan_text=plan_text if isinstance(plan_text, str) else None,
        )
        decision = await self._ask(request)

        if not decision.allow:
            return PermissionResultDeny(
                message=decision.message or t("user_denied", self.lang),
                interrupt=decision.interrupt,
            )

        if kind == KIND_PLAN and self.client is not None:
            # 批完计划就把模式切回 default，否则后面每一次文件改动还会被 plan
            # 模式挡回回调 —— 用户批了计划还要再按十次按钮。
            await self.client.set_permission_mode("default")

        if self.on_allow is not None:
            try:
                await self.on_allow(tool_name, request.tool_use_id)
            except Exception:
                log.warning("放行后的收尾失败", exc_info=True)

        updated_permissions = None
        if decision.remember:
            updated_permissions = _session_scoped(getattr(context, "suggestions", None))
        return PermissionResultAllow(
            updated_input=input_data, updated_permissions=updated_permissions
        )

    async def _handle_questions(self, input_data: dict[str, Any], context: Any):
        """``AskUserQuestion``：一次可能问好几个问题，逐个问过去。

        电话上一次只能报一个问题、四个选项，所以这里串行地问：第一个问题变成
        一次 ``needs_choice`` 停顿，用户按了数字键才问第二个。全程在同一个
        回调里，也就是同一个进程、同一次工具调用——不需要任何 resume。

        用户中途否决（``allow=False``）就整条 deny 掉，让模型自己判断怎么办。
        """
        from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

        questions = input_data.get("questions")
        if not isinstance(questions, list) or not questions:
            # 格式对不上就原样放行：这个工具本身没有副作用，卡住它没有收益。
            return PermissionResultAllow(updated_input=input_data)

        answers: dict[str, Any] = {}
        for item in questions:
            if not isinstance(item, dict):
                continue
            question = str(item.get("question") or item.get("header") or "").strip()
            raw_options = [
                str(opt.get("label"))
                for opt in item.get("options") or []
                if isinstance(opt, dict) and opt.get("label")
            ]
            if not question or len(raw_options) < 2:
                continue
            dropped = max(0, len(raw_options) - MAX_CHOICE_OPTIONS)
            request = ToolRequest(
                kind=KIND_CHOICE,
                tool_name=ASK_TOOL,
                tool_use_id=getattr(context, "tool_use_id", None),
                description=question,
                input=item,
                question=question,
                options=tuple(raw_options[:MAX_CHOICE_OPTIONS]),
                dropped=dropped,
            )
            decision = await self._ask(request)
            if not decision.allow:
                return PermissionResultDeny(
                    message=decision.message or t("user_no_answer", self.lang),
                    interrupt=decision.interrupt,
                )
            if decision.answer:
                answers[question] = decision.answer

        if not answers:
            return PermissionResultAllow(updated_input=input_data)
        return PermissionResultAllow(
            updated_input={"questions": questions, "answers": answers}
        )


def _session_scoped(suggestions: Any) -> list[Any] | None:
    """把 SDK 建议的权限规则改写成「只在本会话生效」。

    SDK 默认给的 suggestion 是 ``destination='localSettings'``，那会写进项目的
    ``.claude/settings.local.json`` —— 用户在电话里说的是「这次这类操作都别再
    问我了」，不是「永久改掉这个仓库的权限配置」。改成 ``session`` 就是原话。
    """
    if not suggestions:
        return None
    scoped = []
    for suggestion in suggestions:
        try:
            import dataclasses

            scoped.append(dataclasses.replace(suggestion, destination="session"))
        except Exception:  # pragma: no cover - suggestion 结构变了就原样用
            scoped.append(suggestion)
    return scoped or None


def build_path_guard(policy: ExecutionPolicy, lang: str = LANG_ZH):
    """造一个 ``PreToolUse`` hook：目录白名单 + 红线命令，两样都硬拒。

    为什么是 hook 而不是 ``disallowed_tools``：SDK 的权限求值顺序里 hook 跑在
    **所有**步骤之前，连 ``bypassPermissions`` 都拦不住它；而 allow 规则会在
    回调之前就把调用放掉，deny 规则的 Bash 匹配又只认命令开头，``sudo dd``、
    ``x && dd`` 这种躲得过去。目录白名单是这套系统真正的安全底线，必须放在
    躲不过去的那一层。
    """
    whitelist = policy.dir_whitelist

    async def guard(input_data: dict[str, Any], tool_use_id: Any, context: Any):
        tool_name = input_data.get("tool_name") or ""
        tool_input = input_data.get("tool_input") or {}

        if tool_name in PATH_TOOLS:
            target = tool_input.get("file_path")
            if isinstance(target, str) and target and not path_allowed(target, whitelist):
                return _deny_hook(t("outside_allowed", lang, path=target))

        if tool_name in SHELL_TOOLS:
            command = tool_input.get("command")
            if isinstance(command, str):
                hits = find_red_lines(command)
                if hits:
                    return _deny_hook(red_line_text(hits, lang))
                # Bash 的越界靠 cwd 判：命令里的相对路径都相对它解析。
                cwd = tool_input.get("cwd")
                if isinstance(cwd, str) and cwd and not path_allowed(cwd, whitelist):
                    return _deny_hook(t("outside_allowed", lang, path=cwd))

        # 返回空 dict = 放行（不是 allow 决定，只是"我没意见"）。
        # 返回 allow 会把整个 can_use_tool 回调跳过掉，那就等于关掉了权限按钮。
        return {}

    return guard


def red_line_text(hits: list[str], lang: str = LANG_ZH) -> str:
    """「这是不允许自动执行的操作（…）」：模型会照着它跟用户解释，所以跟任务的语言走。"""
    if is_en(lang):
        return t("red_line", lang, what=", ".join(RED_LINES_EN.get(hit, hit) for hit in hits))
    return t("red_line", lang, what="、".join(hits))


def _deny_hook(reason: str) -> dict[str, Any]:
    log.warning("hook 拦下越界操作", reason=reason)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


async def _with_images(text: str, images: list[StoredImage]):
    """文字 + 图片 → 一条 stream-json 用户消息（给 ``client.query`` 的异步迭代器）。

    读文件放线程里（几张几百 KB 的 JPEG，不值得卡事件循环）。读不到的图（文件被
    手动删了）跳过并记一条警告——这句话照样发，只是少了那张图；日志里只有 id。
    """
    blocks, missing = await asyncio.to_thread(content_blocks, text, images)
    if missing:
        log.warning("有图片文件读不到，这句话不带它们", images=missing)
    yield {
        "type": "user",
        "message": {"role": "user", "content": blocks},
        "parent_tool_use_id": None,
    }


async def run_task(
    instruction: str,
    policy: ExecutionPolicy,
    *,
    decide: Decider,
    timeout: float = 900,
    resume_session: str | None = None,
    plan_mode: bool = False,
    claude_bin: str | None = None,
    task_model: str | None = None,
    on_event: EventSink | None = None,
    cancel: asyncio.Event | None = None,
    preface: str | None = None,
    save_diff: DiffSink | None = None,
    sensitive: SensitiveRules | None = None,
    images: list[StoredImage] | None = None,
    agent_images: ImageSink | None = None,
    env: dict[str, str] | None = None,
    effort: str | None = None,
    lang: str = LANG_ZH,
) -> RunResult:
    """跑一条任务，直到模型结束、超时，或用户 deny 掉整轮。

    ``decide`` 是权限按钮：每一次落到灰区的工具调用都会 await 它，它想等多久
    就等多久（用户可能在开会）。等待期间**不算超时**——见 ``_PermissionBridge``。

    ``cancel``（2026-09-28）：用户按住说话打断时被置位。这边用 SDK 的
    ``client.interrupt()`` 让模型停在当前这一步（和终端里按 Esc 一样），**不杀
    进程**；然后接着收消息，等 CLI 把收尾的 ``ResultMessage`` 吐出来——那里面
    有 session_id，下一条指令才能 resume 同一段对话，模型也看得到上一轮是被
    打断的。

    ``preface``：只送给模型、不进 transcript 的一段话，放在指令前面（比如
    「上一条被打断了」）。

    文件改动（2026-10-02）：每次 Edit / Write / NotebookEdit 前后各读一次文件，
    成功的那几次在工具结果**之前**推一条 ``file_diff``（摘要），完整 diff 交给
    ``save_diff`` 存起来按需取；这一轮结束后推一条 ``change_summary``（本次净改动）。
    ``sensitive`` 匹配上的文件只报行数，内容不出去——连 tool_use 的入参、
    tool_result 的正文都换成「已隐藏」。见 :mod:`task_server.diffs`。

    ``images``（2026-11-01）：跟着这句话发出去的图片。有图时指令不再是一个字符串，
    而是一条 stream-json 用户消息，``content`` = 文字块 + 每张图一个 base64 图片块
    （``ClaudeSDKClient.query`` 收异步迭代器，0.2.152 起就有），模型直接「看见」图，
    不用再去 Read 文件。transcript 里的 ``user_instruction`` 只多一个
    ``images: [{id, width, height}]``——**不带字节**，App 按 id 另取。

    ``agent_images``（2026-11-01 下半篇）：反过来，agent 发图给用户。给了它（存图的
    回调）才挂进程内 MCP 工具 ``send_image_to_user``、系统提示里加一句、并且这一轮
    agent ``Read`` 过的图 / 新生成的图自动发；每张推一条 ``agent_image`` 事件。见
    :mod:`task_server.agent_images`。

    ``env``（2026-11-05，多接口）：会话钉在第三方 Anthropic 兼容接口上时，给 claude
    子进程的环境变量（地址、Key、模型别名，见 :func:`task_server.providers.build_env`）。
    SDK 把它盖在继承来的环境上，经环境变量交给子进程——Key 不进 argv。不给（Claude
    本机登录）就和以前一模一样，``ClaudeAgentOptions`` 一个字段都不多。

    ``effort``（2026-11-14，选模型和强度）：low / medium / high / xhigh / max，交给
    ``ClaudeAgentOptions.effort``（SDK 0.2.152 → CLI ``--effort``）。CLI 里环境变量
    ``CLAUDE_CODE_EFFORT_LEVEL`` 比 ``--effort`` 优先（2.1.325 二进制里 ``_ce``：先看 env），
    用户 / 某家文档让配在 ~/.claude/settings.json 里的那个会把选择盖掉——所以选了强度时
    env 里也带上同一个值。不选就两样都不带，和以前一样。

    ``lang``（2026-11-28，英文支持）：``en`` 时系统提示换成英文那份（要模型用英文口语
    总结）、权限描述说英文。默认中文，和以前逐字相同。
    """
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
    from claude_agent_sdk.types import (
        AssistantMessage,
        HookMatcher,
        ResultMessage,
        SystemMessage,
        TextBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    rules = sensitive or SensitiveRules()
    bridge = _PermissionBridge(decide, on_event, rules, lang)
    tracker = DiffTracker(policy.workdir, rules, lang=lang)

    async def refresh_bash_snapshot(tool_name: str, tool_use_id: str | None) -> None:
        if tool_name in BASH_TOOLS:
            await asyncio.to_thread(tracker.bash_refresh, tool_use_id)

    bridge.on_allow = refresh_bash_snapshot

    # agent 发图给用户（2026-11-01）。只放行这一个 MCP 工具（全名），别的权限一点不放宽。
    sender: AgentImageSender | None = None
    allowed_tools = list(policy.allowed_tools)
    mcp_servers: dict[str, Any] = {}
    append_prompt = system_prompt_for(lang)
    if agent_images is not None:
        roots: list[Path] = []
        for root in policy.dir_whitelist:
            try:
                roots.append(root.expanduser().resolve())
            except (OSError, RuntimeError):
                continue
        sender = AgentImageSender(
            sink=agent_images,
            on_event=on_event,
            allowed_roots=tuple(roots),
            workdir=policy.workdir,
            is_sensitive=rules.matches,
            lang=lang,
        )
        mcp_servers[TOOL_SERVER_NAME] = build_image_tool(sender)
        allowed_tools.append(TOOL_FULL_NAME)
        append_prompt = system_prompt_for(lang) + image_tool_prompt(lang)

    # 只在第三方接口时才带 env：Claude 那条路的 options 和以前逐字段相同。
    provider_options: dict[str, Any] = {"env": dict(env)} if env else {}
    if effort:
        provider_options["effort"] = effort
        provider_options["env"] = {**provider_options.get("env", {}), EFFORT_ENV: effort}
    options = ClaudeAgentOptions(
        **provider_options,
        cwd=str(policy.workdir),
        add_dirs=[str(p) for p in policy.dir_whitelist],
        allowed_tools=allowed_tools,
        disallowed_tools=list(policy.disallowed_tools),
        permission_mode="plan" if plan_mode else "default",
        can_use_tool=bridge,
        hooks={
            "PreToolUse": [
                HookMatcher(matcher=None, hooks=[build_path_guard(policy, lang), tracker.pre_hook])
            ],
            # 只在工具成功时来：被拒绝 / 执行失败 / 被打断的改动自然没有 diff。
            "PostToolUse": [HookMatcher(matcher=None, hooks=[tracker.post_hook])],
            # Bash 退出码非 0 时走这里：命令跑了一半也可能已经删了 / 改了文件，照实报；
            # 被打断的（is_interrupt）不报。
            "PostToolUseFailure": [HookMatcher(matcher=None, hooks=[tracker.failure_hook])],
        },
        # 逐字流式：M2 只是打开它，partial 不落库（终端页的最终文本以
        # AssistantMessage 为准，那本来就是合并后的结果）。M3 转推 WS 时要用。
        include_partial_messages=True,
        resume=resume_session,
        cli_path=resolve_cli_path(claude_bin),
        # 空字符串表示「不钉，跟随用户当时的设置」——见 config.task_model 的
        # 注释。传 None 时 SDK 就不带 --model，交给 CLI 自己的默认值/被
        # resume 会话原本的模型。
        model=task_model or None,
        system_prompt={
            "type": "preset",
            "preset": "claude_code",
            "append": append_prompt,
        },
        mcp_servers=mcp_servers,
    )

    log.info(
        "启动 Agent SDK",
        workdir=str(policy.workdir),
        resume=bool(resume_session),
        model=options.model,
        effort=effort,
        # 只记「是不是第三方」和地址，env 里有 Key，整份绝不进日志。
        base_url=(env or {}).get("ANTHROPIC_BASE_URL") or None,
        plan=plan_mode,
        instruction=said(instruction, 120),
    )
    if on_event is not None:
        instruction_event: dict = {"text": instruction}
        if images:
            instruction_event["images"] = [image.ref() for image in images]
        on_event("user_instruction", instruction_event)

    state = RunResult(ok=False)
    started = time.monotonic()
    # 碰过敏感文件的那几次工具调用：它们的结果正文也不能出去（Edit 的结果
    # 里带着 `cat -n` 片段，Read 的结果就是全文）。
    hidden_results: set[str] = set()
    # tool_use_id → (工具名, 入参)：工具跑完之后看它碰过哪些图片（自动发图）。
    tool_calls: dict[str, tuple[str, dict[str, Any]]] = {}

    def emit_diff(diff: FileDiff, kind: str = "file_diff") -> None:
        if diff.rows is not None and save_diff is not None:
            try:
                save_diff(diff.diff_id, diff.summary, diff.rows)
            except Exception:  # 存不下来就别让 App 去取一个不存在的 id
                log.warning("存完整 diff 失败", exc_info=True)
                diff.summary["has_full"] = False
        if kind and on_event is not None:
            on_event(kind, diff.summary)

    def emit_changes() -> None:
        """这一轮收尾：没来得及报的改动补上，再报一次本次净改动。"""
        try:
            for diff in tracker.leftovers():
                emit_diff(diff)
            summary = tracker.summary()
        except Exception:
            log.warning("汇总本次改动失败", exc_info=True)
            return
        if summary is None:
            return
        payload, diffs = summary
        for diff in diffs:
            emit_diff(diff, kind="")
        if on_event is not None:
            on_event("change_summary", payload)

    async def pump(client) -> None:
        async for message in client.receive_response():
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        if block.text.strip() and on_event is not None:
                            on_event("assistant_text", {"text": block.text})
                    elif isinstance(block, ToolUseBlock):
                        if block.name in WRITING_TOOLS:
                            path = block.input.get("file_path")
                            if isinstance(path, str) and path not in state.changed_files:
                                state.changed_files.append(path)
                        if sender is not None and isinstance(block.input, dict):
                            tool_calls[block.id] = (block.name, block.input)
                        shown = block.input
                        path = target_path(block.input)
                        if path is not None and rules.matches(path):
                            hidden_results.add(block.id)
                            shown = redact_input(block.input, rules, lang)
                        if on_event is not None:
                            on_event(
                                "tool_use",
                                {
                                    "tool_use_id": block.id,
                                    "name": block.name,
                                    "input": shown,
                                },
                            )
            elif isinstance(message, UserMessage) and isinstance(message.content, list):
                for block in message.content:
                    if isinstance(block, ToolResultBlock) and on_event is not None:
                        # diff 排在结果前面：App 收到 diff 就知道这次改成了，
                        # 紧跟着的那条「文件已更新」结果行可以不画。
                        diff = tracker.settle(block.tool_use_id, ok=not block.is_error)
                        if diff is not None:
                            emit_diff(diff)
                        raw = _as_text(block.content)
                        text, truncated = _truncate(raw, lang)
                        if block.tool_use_id in hidden_results:
                            text, truncated = hidden_text(lang), False
                        on_event(
                            "tool_result",
                            {
                                "tool_use_id": block.tool_use_id,
                                "is_error": bool(block.is_error),
                                "content": text,
                                "truncated": truncated,
                            },
                        )
                        # Bash 改的文件（2026-10-03）排在结果**后面**：命令 → 输出 →
                        # 它改了哪些文件，和终端里看到的顺序一样。这几行不顶替
                        # Bash 那一行（它们的 tool_use_id 是 null，挂在 via_tool_use_id 上）。
                        try:
                            bash_diffs = tracker.settle_bash(
                                block.tool_use_id, ok=not block.is_error, content=raw
                            )
                        except Exception:
                            log.warning("算 Bash 改动失败", exc_info=True)
                            bash_diffs = []
                        for bash_diff in bash_diffs:
                            emit_diff(bash_diff)
                        # 自动发图（2026-11-01）：排在结果和 diff 后面。失败的调用、碰过
                        # 敏感文件的调用不看。
                        call = tool_calls.pop(block.tool_use_id, None)
                        if (
                            sender is not None
                            and call is not None
                            and not block.is_error
                            and block.tool_use_id not in hidden_results
                        ):
                            await sender.after_tool(*call)
            elif isinstance(message, SystemMessage):
                # 开场那条 init 就带着 session_id。打断时要是等不到收尾的
                # ResultMessage，至少还有它，下一条指令照样能 resume。
                if message.subtype == "init" and not state.session_id:
                    sid = (message.data or {}).get("session_id")
                    if isinstance(sid, str) and sid:
                        state.session_id = sid
            elif isinstance(message, ResultMessage):
                state.session_id = message.session_id
                state.result_text = message.result or ""
                state.duration_ms = message.duration_ms
                state.cost_usd = message.total_cost_usd
                state.ok = not message.is_error
                if message.is_error:
                    state.error = message.result or t("claude_error", lang)
                if on_event is not None:
                    on_event(
                        "result",
                        {
                            "is_error": message.is_error,
                            "session_id": message.session_id,
                            "duration_ms": message.duration_ms,
                            "cost_usd": message.total_cost_usd,
                            "num_turns": message.num_turns,
                            "terminal_reason": message.terminal_reason,
                            "text": message.result or "",
                        },
                    )
                if (message.terminal_reason or "").startswith("aborted"):
                    state.interrupted = True

    async def watchdog(client) -> None:
        """超时看门狗。等人的时间不计入——那是在等人，不是在跑。"""
        while True:
            await asyncio.sleep(1.0)
            running = time.monotonic() - started - bridge.waited_seconds
            if running > timeout:
                log.warning("执行超时，中断", timeout=timeout)
                state.timed_out = True
                with_suppress = getattr(client, "interrupt", None)
                if with_suppress is not None:
                    try:
                        await client.interrupt()
                    except Exception:
                        log.debug("interrupt 失败，直接断开")
                return

    async def canceller(client) -> None:
        """用户按住说话打断：让模型干净地停在当前这一步。

        interrupt 之后**不立刻返回**：pump 还在收，CLI 收尾会吐一条
        ResultMessage（带 session_id），pump 收完自己结束，``asyncio.wait``
        就醒了。等不到的话 ``CANCEL_GRACE_SECONDS`` 后由这里结束。
        """
        assert cancel is not None
        await cancel.wait()
        log.info("用户打断，让模型停在当前这一步")
        state.interrupted = True
        try:
            await client.interrupt()
        except Exception:
            log.warning("interrupt 失败，直接断开", exc_info=True)
            return
        await asyncio.sleep(CANCEL_GRACE_SECONDS)
        log.warning("打断之后等不到收尾消息，直接断开", grace=CANCEL_GRACE_SECONDS)

    try:
        # SDK 会为 allowed_tools 里的裸工具名（Read/Grep/WebSearch…）发一条
        # CanUseToolShadowedWarning，提醒"这些不会走 can_use_tool"。那正是
        # 白名单档的定义，不是配置错误，压掉噪音。
        from claude_agent_sdk.types import CanUseToolShadowedWarning

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", CanUseToolShadowedWarning)
            client = ClaudeSDKClient(options=options)
            await client.connect()
        bridge.client = client
        try:
            prompt = f"{preface}\n\n{instruction}" if preface else instruction
            if images:
                await client.query(_with_images(prompt, images))
            else:
                await client.query(prompt)
            guard = asyncio.create_task(watchdog(client), name="run-timeout")
            pumping = asyncio.create_task(pump(client), name="run-pump")
            jobs = {guard, pumping}
            if cancel is not None:
                jobs.add(asyncio.create_task(canceller(client), name="run-cancel"))
            try:
                done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for job in jobs:
                    if not job.done():
                        job.cancel()
                for job in jobs:
                    try:
                        await job
                    except asyncio.CancelledError:
                        pass
        finally:
            await client.disconnect()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # SDK 的异常种类很多，统一收成一次失败
        log.exception("Agent SDK 执行失败")
        emit_changes()
        if on_event is not None:
            on_event("error", {"message": plain_sdk_error(exc, lang)})
        return RunResult(
            ok=False,
            session_id=state.session_id,
            changed_files=state.changed_files,
            error=plain_sdk_error(exc, lang),
        )

    emit_changes()

    if state.timed_out:
        state.ok = False
        state.error = timeout_text(timeout, lang)
        return state

    log.info("执行结束", ok=state.ok, changed=len(state.changed_files))
    return state
