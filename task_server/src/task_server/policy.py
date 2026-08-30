"""安全边界：目录白名单、工具白名单、危险操作口头确认。

一个能被电话唤起的 agent 等于把 shell 暴露在电话线上，所以这里的约束是硬性的，
不做成可选项。三道防线：

1. **目录白名单** —— agent 只能在 ``ALLOWED_DIRS`` 之下工作，路径解析后再校验，
   ``..`` 和符号链接都跑不出去。
2. **工具白名单** —— ``claude -p`` 只拿到安全工具集，配合 ``--permission-mode dontAsk``，
   不在白名单里的操作会被直接拒绝而不是挂起等人（headless 下没人能应答）。
3. **口头确认** —— 需要危险操作时，让 Claude 停下来输出一个约定标记而不是硬闯。
   执行器据此把任务转入 ``needs_confirm`` 并回拨请求放行，得到许可后再用
   ``--resume`` 带着放宽的权限续跑。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

# Claude 需要危险操作时，约定输出这一行而不是直接执行。
# 执行器扫描 stdout 找它，取出后面的描述作为 pending_action。
CONFIRM_MARKER = "NEEDS_CONFIRMATION:"

# 计划模式的文本标记，与 CONFIRM_MARKER 并列
PLAN_SUMMARY_MARKER = "PLAN_SUMMARY:"
CHOICE_QUESTION_MARKER = "NEEDS_CHOICE:"
CHOICE_OPTION_MARKER = "CHOICE:"

# 追加到系统提示，把「停下来请求确认」的协议讲清楚。
CONFIRM_PROTOCOL_PROMPT = f"""\
你正在被一个电话语音系统调度执行任务，用户不在电脑前，无法回答任何交互式提问。

规则：
- 只在授权目录内工作，不要访问目录之外的任何路径。
- 如果任务需要执行破坏性或不可逆的操作（删除文件、git push、git reset --hard、
  修改权限、往外发送数据、安装或发布软件包等），不要执行，也不要寻找绕过办法。
  改为立刻停止，并在回复的最后单独一行输出：
  {CONFIRM_MARKER} <用一句中文说明你需要执行什么以及为什么>
- 只读的联网查资料（WebSearch）不算破坏性操作。你手上有这个工具时直接用，
  不要为它停下来请求授权。
- 任务完成后，用两三句中文总结你做了什么。这段话会被念给用户听，
  所以不要念代码、完整路径或长列表，说人话。
"""

# 默认工具集：读写授权目录内的文件，以及一批只读的 shell 命令。
# 注意 Bash 规则里 ` *` 前的空格不能省 —— 没有它 `Bash(git diff*)` 会连
# `git diff-index` 一起放行。
SAFE_TOOLS: tuple[str, ...] = (
    "Read",
    "Glob",
    "Grep",
    "Edit",
    "Write",
    "NotebookEdit",
    "TodoWrite",
    # 只读、无副作用，却曾经是最常见的卡点：调研类任务（"去查一下 X"）
    # 没有它一步都走不动，只能停下来请求授权，而放行逻辑又给不出这个工具
    # （见 executor.ESCALATION_TOOLS），于是白白打一通电话还是干不成。
    # WebFetch 能拉取任意 URL，风险面大一截，仍然留在放行时才给的那一档。
    "WebSearch",
    "Bash(git status *)",
    "Bash(git status)",
    "Bash(git diff *)",
    "Bash(git diff)",
    "Bash(git log *)",
    "Bash(git show *)",
    "Bash(git branch *)",
    "Bash(git branch)",
    "Bash(ls *)",
    "Bash(cat *)",
    "Bash(pytest *)",
    "Bash(pytest)",
    "Bash(npm test *)",
    "Bash(npm run test *)",
    "Bash(ruff *)",
)

# plan 模式允许的工具：只读的信息获取，加 git 的只读子命令。
#
# 为什么不用 CLI 的 --permission-mode plan：实测它无视 --allowedTools ——
# 只放行 Read 时它仍然用了 Glob、PowerShell，并 Write 到 ~/.claude/plans/，
# 那在白名单目录之外。工具白名单是这套系统的第二道防线，不能为了省事绕掉。
#
# 为什么连 Bash(pytest *) / Bash(cat *) 这些"安全"的也一并摘掉：只去掉
# Edit/Write/NotebookEdit 撑不起"计划期间不可能修改文件"这句话。跑项目
# 自己的测试套件就是执行项目里的任意代码（conftest、fixture 想写哪儿写
# 哪儿）；`cat a > b` 也匹配 `Bash(cat *)`——前缀规则管的是命令开头，
# 重定向在它管辖之外。出一份计划本来就不需要跑测试，这点便利换不来那个
# 风险面。
#
# 写成"从 SAFE_TOOLS 里挑"而不是"从 SAFE_TOOLS 里减"：加法默认拒绝，
# 以后往 SAFE_TOOLS 里加一个新的执行型工具不会悄悄漏进计划阶段；同时
# 也保证了 PLAN_TOOLS 始终是 SAFE_TOOLS 的子集。
_PLAN_ALLOWED = frozenset(
    {
        "Read",
        "Glob",
        "Grep",
        "TodoWrite",
        "Bash(git status *)",
        "Bash(git status)",
        "Bash(git diff *)",
        "Bash(git diff)",
        "Bash(git log *)",
        "Bash(git show *)",
        "Bash(git branch *)",
        "Bash(git branch)",
    }
)

PLAN_TOOLS: tuple[str, ...] = tuple(t for t in SAFE_TOOLS if t in _PLAN_ALLOWED)

PLAN_PROTOCOL_PROMPT = f"""\
现在是计划模式。不要修改任何文件，也不要试图跑测试或执行命令，只输出计划
—— 你手上确实只有只读的工具（看文件、搜索、以及 git 的只读子命令）。

回复的最后单独一行输出：
{PLAN_SUMMARY_MARKER} <三到四句口语摘要：要改哪几个文件、干什么、风险在哪>

这一行会被念给用户听，所以说人话，不要念路径、代码或长列表。
摘要之外的正文写详细计划，用户可以按键要求听全文。
"""

CHOICE_PROTOCOL_PROMPT = f"""\
如果你遇到必须由用户拍板才能继续的岔路（而不是你自己能判断的细节），
停下来，在回复最后按这个格式输出，然后结束本轮：

{CHOICE_QUESTION_MARKER} <一句话问题>
{CHOICE_OPTION_MARKER} <选项一>
{CHOICE_OPTION_MARKER} <选项二>

最多四个选项，用户会在电话上按数字键选。选项要短，一句话能念完。
不确定的细节自己决定就好，不要为小事打断用户。

这个格式只用来问「往哪条路走」。**权限不够不要用它问** —— 缺工具、缺权限
一律用上面的 {CONFIRM_MARKER} 那一行，那是系统唯一认得的授权通道，
写成选项的话用户开着自动模式也批不掉它。
"""

# 被识别为危险的命令。用于两处：校验放行请求的合理性，以及在执行器里
# 对 Claude 声称要做的事做一次独立复核，不完全依赖模型自觉。
DANGEROUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\s+(-\w*[rf]\w*\s+)+", re.I), "递归或强制删除文件"),
    (re.compile(r"\bgit\s+push\b", re.I), "推送到远端仓库"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.I), "丢弃本地改动"),
    (re.compile(r"\bgit\s+clean\s+-\w*[fd]", re.I), "清除未跟踪文件"),
    (re.compile(r"\b(curl|wget|Invoke-WebRequest)\b", re.I), "对外发起网络请求"),
    (re.compile(r"\b(chmod|chown|icacls)\b", re.I), "修改文件权限"),
    (re.compile(r"\b(dd|mkfs|diskpart|format)\b", re.I), "磁盘级操作"),
    (re.compile(r"\b(shutdown|reboot|Stop-Computer)\b", re.I), "关机或重启"),
    (re.compile(r"\b(npm|pip|poetry|cargo)\s+publish\b", re.I), "发布软件包"),
    (re.compile(r"\bRemove-Item\b.*-Recurse", re.I), "递归删除"),
    (re.compile(r">\s*/dev/(sd|nvme)", re.I), "直接写块设备"),
)


# 放行请求里的**自然语言意图**特征。和 DANGEROUS_PATTERNS 分开两张表，因为
# 两者的输入根本不是一回事：DANGEROUS_PATTERNS 审的是命令文本（"rm -rf x"），
# 这张表读的是 claude 用中文写给用户听的那句请求（"我需要放行联网搜索和网页
# 抓取"）。拿命令正则去匹配中文描述一条都命中不了 —— 实测就是这样只授予了
# Bash，批准了等于没批准，续跑照样被拒，转头再问一次。
#
# 只列网络这一类：其余危险类别（删除、push、改权限……）都是 shell 命令，
# 而放行时本来就会整个放开 Bash（见 executor.APPROVAL_SHELL），再逐条推断
# 没有意义。真正会漏掉的只有 Bash 之外的独立工具。
REQUEST_INTENT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"联网|上网|网络访问|访问网络|网页抓取|抓取网页|抓取.{0,4}页面"
            r"|搜索引擎|联网搜索|网上搜|去网上|查阅.{0,6}网|访问.{0,6}(GitHub|HuggingFace|网站|网址|链接)",
            re.I,
        ),
        "对外发起网络请求",
    ),
)


class PolicyViolation(Exception):
    """请求越过了安全边界。"""


def _normalized(path: Path) -> str:
    """归一化到可比较的形式。Windows 路径大小写不敏感，必须 normcase。"""
    return os.path.normcase(str(path))


def contains(parent: Path, child: Path) -> bool:
    """child 是否位于 parent 之内（含 parent 自身）。"""
    p = _normalized(parent)
    c = _normalized(child)
    return c == p or c.startswith(p + os.sep)


def resolve_workdir(requested: str | Path, allowed_dirs: list[Path]) -> Path:
    """把请求的工作目录解析为真实路径，并确认它在白名单之内。

    先 ``resolve()`` 再比较，所以 ``..``、符号链接、相对路径都无法逃逸。
    """
    if not allowed_dirs:
        raise PolicyViolation("未配置 ALLOWED_DIRS，出于安全考虑拒绝执行任何任务")

    candidate = Path(requested).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PolicyViolation(f"工作目录不存在或无法解析：{requested}") from exc

    if not resolved.is_dir():
        raise PolicyViolation(f"工作目录不是一个目录：{resolved}")

    for allowed in allowed_dirs:
        try:
            allowed_resolved = allowed.expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if contains(allowed_resolved, resolved):
            return resolved

    raise PolicyViolation(f"{resolved} 不在允许的工作目录白名单内")


def find_dangerous(text: str) -> list[str]:
    """在一段文本里找出所有危险操作特征，返回人话描述。

    只认命令字面量。给授权请求推工具时用 :func:`find_request_intents`。
    """
    hits: list[str] = []
    for pattern, description in DANGEROUS_PATTERNS:
        if pattern.search(text) and description not in hits:
            hits.append(description)
    return hits


def find_request_intents(text: str) -> list[str]:
    """从一句授权请求里推出它要做的危险类别。

    命令字面量和中文意图两条线都认 —— claude 写给用户听的那句请求既可能是
    "需要用 curl 拉取远端数据"，也可能是"我需要放行联网搜索和网页抓取"，
    只认前者的话后者会一无所获。
    """
    hits = find_dangerous(text)
    for pattern, description in REQUEST_INTENT_PATTERNS:
        if pattern.search(text) and description not in hits:
            hits.append(description)
    return hits


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    """一次 claude -p 调用的权限配置。"""

    workdir: Path
    allowed_tools: tuple[str, ...] = SAFE_TOOLS
    # 放行某个危险操作时临时追加的规则，例如 ("Bash(git push *)",)
    escalations: tuple[str, ...] = ()

    @property
    def tool_argument(self) -> str:
        return ",".join((*self.allowed_tools, *self.escalations))

    def escalated_with(self, extra_tools: tuple[str, ...]) -> ExecutionPolicy:
        return ExecutionPolicy(
            workdir=self.workdir,
            allowed_tools=self.allowed_tools,
            escalations=(*self.escalations, *extra_tools),
        )

    @classmethod
    def for_planning(cls, workdir: Path) -> ExecutionPolicy:
        """只读的计划用配置。escalations 恒为空 —— 计划阶段没有任何理由提权。"""
        return cls(workdir=workdir, allowed_tools=PLAN_TOOLS)


def build_claude_command(
    instruction: str,
    policy: ExecutionPolicy,
    *,
    claude_bin: str = "claude",
    resume_session: str | None = None,
    extra_system_prompt: str = "",
) -> list[str]:
    """拼出 headless 调用的完整 argv。

    - ``--output-format stream-json --verbose`` 让我们能边跑边看事件流，
      从中提取 session_id、改动的文件和最终结果。
    - ``--permission-mode dontAsk`` 关键：headless 下没人能应答权限提问，
      未授权的操作必须被直接拒绝而不是把进程挂在那里。
    """
    system_prompt = CONFIRM_PROTOCOL_PROMPT
    if extra_system_prompt:
        system_prompt = f"{system_prompt}\n{extra_system_prompt}"

    argv = [
        claude_bin,
        "-p",
        instruction,
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        policy.tool_argument,
        "--add-dir",
        str(policy.workdir),
        "--append-system-prompt",
        system_prompt,
    ]
    if resume_session:
        argv += ["--resume", resume_session]
    return argv
