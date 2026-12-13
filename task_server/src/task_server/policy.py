# SPDX-License-Identifier: AGPL-3.0-only
"""安全边界：目录白名单、三档工具权限、红线硬拒。

一个能被电话唤起的 agent 等于把 shell 暴露在电话线上，所以这里的约束是硬性的，
不做成可选项。

M2 之前这里还有第四样东西：一套「让模型输出 ``NEEDS_CONFIRMATION:`` 文本标记
来求助」的口头确认协议。它整批退役了 —— 授权通道现在是 Agent SDK 的
``can_use_tool`` 回调，工具名和入参由 SDK 结构化地交到手上，不再从中文描述里
用正则猜。四步猜测链路（模型愿不愿意输出标记 → 我们能不能解析 → 正则能不能
猜对工具 → 新进程 resume 后会不会以同样方式再试）连同它衍生出的那些死循环
预算一起删掉了。

现在是三档：

1. **白名单**（``SAFE_TOOLS`` → ``allowed_tools``）—— 自动放行，不打扰用户。
2. **灰区**（其余一切）—— 落到 ``can_use_tool`` 回调，变成电话上的一次按键。
3. **红线**（``RED_LINE_TOOLS`` → ``disallowed_tools``，外加 ``PreToolUse`` hook）
   —— 永不自动，auto 模式也批不掉。

外加一道贯穿三档的**目录白名单**：agent 只能在 ``ALLOWED_DIRS`` 之下工作，
路径解析后再校验，``..`` 和符号链接都跑不出去。它由 ``PreToolUse`` hook 强制，
而不是靠 ``allowed_tools`` —— 实测（见 SDK 权限文档的求值顺序）hook 跑在所有
权限步骤**之前**，连 ``bypassPermissions`` 都拦不住它，而 allow 规则会把工具
调用在回调之前就放掉。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import winpaths, winshell

# 追加到 Claude Code 预设系统提示后面的一段。
#
# 只剩「你在被电话调度、说人话」这一半：原来那一半（约定输出
# NEEDS_CONFIRMATION / NEEDS_CHOICE / PLAN_SUMMARY 标记）已经由 SDK 的权限
# 回调取代。**不要**再往这里写「遇到没权限的操作就停下来告诉用户」之类的话——
# 那正是我们要它别做的事：它该照常发起工具调用，权限由回调阻塞并询问用户，
# 它会在同一个进程里从阻塞点继续。
#
# 「写文件用 Write / Edit」那一条（2026-10-03）：agent 爱用 ``touch``、
# ``printf >> f``、``cat > f <<EOF`` 写文件，这些不在白名单里（``Bash(cat *)``
# 放行的是只读的 cat，带重定向的组合命令不算），每条都弹一次批准；而 Write / Edit
# 本来就自动放行、还能给出带真实行号的 diff。只改提示、不放宽 ``SAFE_TOOLS``。
EXTRA_SYSTEM_PROMPT = """\
你正在被一个电话语音系统调度执行任务，用户不在电脑前，看不到屏幕。

- 只在授权目录内工作，不要访问目录之外的任何路径。
- 需要权限的操作**照常发起**，系统会替你征求用户同意再继续；不要为了绕开
  权限而换一条更隐蔽的路子，也不要停下来用文字请求授权。
- 被拒绝时如实说明做不到，或者换一个不需要该权限的办法。
- 新建、修改、追加文件内容一律用 Write / Edit（或 MultiEdit）工具，不要用 Bash 的
  touch、echo >、printf >>、cat >/heredoc、sed -i、tee 等写文件；Bash 只用来运行
  程序和查看信息。删除、移动文件仍然用 Bash（这类会照常请用户批准）。
- 任务完成后，用两三句中文总结你做了什么。这段话会被念给用户听，
  所以不要念代码、完整路径或长列表，说人话。
"""

# 英文那一份（2026-11-28，英文支持）：同样几条，最后一条改成「用两三句英文口语总结」。
# 多一句「始终用英文回话」：系统里还有几处给模型看的中文附注（发图工具的说明等），
# 不说清楚的话模型可能跟着那几句改说中文。
EXTRA_SYSTEM_PROMPT_EN = """\
You are being driven by a phone-style voice system. The user is away from the computer and cannot see the screen.

- Work only inside the authorised directories; never touch any path outside them.
- Make permission-requiring calls **as usual** — the system will ask the user for consent and then let you continue.
  Don't look for a sneakier route around a permission, and don't stop to ask for permission in text.
- If something is denied, say plainly that you can't do it, or use an approach that doesn't need that permission.
- Create, modify or append to files only with the Write / Edit (or MultiEdit) tools — never with Bash touch, echo >,
  printf >>, cat >/heredoc, sed -i, tee and the like. Use Bash only to run programs and inspect things.
  Deleting or moving files still goes through Bash (the user will be asked to approve those as usual).
- Always reply to the user in English, even if some system notes are written in Chinese.
- When the task is done, summarise what you did in two or three short sentences of plain spoken English. It will be
  read aloud to the user, so don't read out code, full paths or long lists — talk like a person.
"""


def system_prompt_for(lang: str) -> str:
    """这一轮追加的系统提示：英文任务用英文那份，其余（含老任务）原样中文。"""
    return EXTRA_SYSTEM_PROMPT_EN if lang == "en" else EXTRA_SYSTEM_PROMPT

# 默认工具集：读写授权目录内的文件，以及一批只读的 shell 命令。
# 注意 Bash 规则里 ` *` 前的空格不能省 —— 没有它 `Bash(git diff*)` 会连
# `git diff-index` 一起放行。
#
# 这一档进 SDK 的 ``allowed_tools``，也就是**不会**触发 can_use_tool。
# SDK 为此会发一条 CanUseToolShadowedWarning，那正是我们要的效果，见 runner。
SAFE_TOOLS: tuple[str, ...] = (
    "Read",
    "Glob",
    "Grep",
    "Edit",
    "Write",
    "NotebookEdit",
    "TodoWrite",
    # 只读、无副作用，却曾经是最常见的卡点：调研类任务（"去查一下 X"）
    # 没有它一步都走不动。WebFetch 能拉取任意 URL，风险面大一截，
    # 仍然留在灰区（每次问一句）。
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

# 红线：连 auto 模式也不该批的那几类，写成 scoped 规则进 ``disallowed_tools``。
#
# 从原来的 DANGEROUS_PATTERNS 里挑出来的**只有**这几类。其余那些（rm、
# git push、chmod、curl……）不再是"危险模式"而是普通灰区：它们会规规矩矩地
# 弹一次按钮，用户批了就干。把它们也写进红线等于永远做不了，而用户明明是
# 想让它做才打的电话。
#
# 为什么用 scoped 规则（``Bash(dd *)``）而不是裸名（``Bash``）：裸名的 deny
# 规则会把整个 Bash 工具从模型上下文里摘掉——那样连 `ls` 都跑不了。scoped
# 规则只拦匹配的那几条命令，其余 Bash 调用照常落到灰区回调。
#
# **不能只靠它**：Bash 规则匹配的是命令开头，`sudo dd ...`、`x && dd ...`
# 这种写法未必命中。真正的兜底是下面的 RED_LINE_PATTERNS + PreToolUse hook，
# hook 跑在所有权限步骤之前，连 bypassPermissions 都拦不住。两道一起上。
RED_LINE_TOOLS: tuple[str, ...] = (
    "Bash(dd *)",
    "Bash(mkfs *)",
    "Bash(mkfs.*)",
    "Bash(diskpart *)",
    "Bash(format *)",
    "Bash(shutdown *)",
    "Bash(reboot *)",
    "Bash(reboot)",
    "Bash(halt *)",
    "Bash(halt)",
    "Bash(npm publish *)",
    "Bash(npm publish)",
    "Bash(pip publish *)",
    "Bash(poetry publish *)",
    "Bash(poetry publish)",
    "Bash(cargo publish *)",
    "Bash(cargo publish)",
)

# hook 侧的红线判据：同样几类，但认的是命令文本任意位置，管道、`&&`、
# `sudo` 前缀都躲不掉。描述文案会原样念给用户听，所以写成人话。
RED_LINE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|[\s;&|(])(dd|mkfs(\.\w+)?|diskpart|newfs)\s", re.I), "磁盘级操作"),
    (re.compile(r"(?:^|[\s;&|(])(shutdown|reboot|halt|poweroff)\b", re.I), "关机或重启"),
    (re.compile(r"\b(npm|pip|pip3|poetry|cargo|gem|twine)\s+publish\b", re.I), "发布软件包"),
    (re.compile(r"\btwine\s+upload\b", re.I), "发布软件包"),
    (re.compile(r">\s*/dev/(sd|nvme|disk)", re.I), "直接写块设备"),
)

# 跑 shell 命令的工具：入参里的 ``command`` 都要过红线，``cwd`` 都要过目录白名单。
# ``PowerShell`` 是 Claude Code 在 Windows 上可能给的第二个 shell 工具；它不在白名单档里，
# 所以每次都会问人，这里保证红线对它同样生效。
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})

# 会往文件里写东西的工具，用来收集改动清单，也用来决定 hook 要不要校验路径。
WRITING_TOOLS = frozenset({"Edit", "Write", "NotebookEdit", "MultiEdit"})

# 带 file_path 参数、需要过一遍目录白名单的工具。Read 也在内——白名单管的是
# "能看到哪些文件"，不只是"能改哪些文件"。
PATH_TOOLS = frozenset(WRITING_TOOLS | {"Read"})

# 目录白名单之外仍然放行的例外。
#
# ``~/.claude/plans/`` 是 plan 模式实测会写的地方：spike 里模型在出计划时
# 先 Write 了一份 `~/.claude/plans/xxx.md`，再用 ExitPlanMode 把全文交上来。
# 拦掉它 plan 模式就跑不动，而那是 Claude Code 自己的草稿目录，不是用户数据。
# 计划正文我们本来就从 ExitPlanMode 的入参里拿，不依赖这个文件。
def _path_exceptions() -> tuple[Path, ...]:
    return (Path.home() / ".claude" / "plans",)


class PolicyViolation(Exception):
    """请求越过了安全边界。

    ``code`` 是机器可读的原因（2026-11-28，选项目）：App 靠它决定要不要给「申请」按钮。
    ``path`` 是解析出来的真实路径（能解析时），只在服务端内部用，不原样发给手机。
    """

    code: str = "policy_violation"

    def __init__(self, message: str, *, code: str | None = None, path: Path | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.path = path


# PolicyViolation.code 的取值。
CODE_NO_ALLOWED_DIRS = "no_allowed_dirs"
CODE_WORKDIR_MISSING = "workdir_missing"
CODE_WORKDIR_NOT_DIR = "workdir_not_dir"
CODE_WORKDIR_NOT_ALLOWED = "workdir_not_allowed"
CODE_WORKDIR_IS_AHOY = "workdir_is_ahoy"

# Ahoy 自己装在哪（2026-12-12，Windows 安装包可以选安装位置了）。启动器把安装文件夹放进这个环境变量；
# 没设（macOS、从源码跑）就没有这一条。默认位置在 AppData 里，名单本来就整棵拒掉；装到别处之后
# 靠这里：**agent 不能在 Ahoy 的程序文件夹里干活、也不能用文件工具改里面的文件**——那里面是
# 管着它的那套代码。安装文件夹外面那一圈（比如装在某个项目树里）照常能用。
ENV_INSTALL_DIR = "AHOY_INSTALL_DIR"


def install_dir() -> Path | None:
    raw = (os.environ.get(ENV_INSTALL_DIR) or "").strip()
    if not raw:
        return None
    try:
        return Path(raw).resolve()
    except (OSError, RuntimeError):
        return Path(raw)


def inside_install_dir(path: Path) -> bool:
    """``path`` 是不是 Ahoy 的安装文件夹或者在它里面。"""
    root = install_dir()
    return root is not None and contains(root, path)


def _normalized(path: Path) -> str:
    """归一化到可比较的形式。macOS 路径大小写不敏感，必须 normcase。"""
    return os.path.normcase(str(path))


def contains(parent: Path, child: Path) -> bool:
    """child 是否位于 parent 之内（含 parent 自身）。"""
    p = _normalized(parent)
    c = _normalized(child)
    return c == p or c.startswith(p + os.sep)


def guarded_path(path: str | Path) -> Path | None:
    """要解析的路径。Windows 上先过 :func:`winpaths.guard`（设备路径之类拿不准的写法 → None = 拒绝）。"""
    if os.name != "nt":
        return Path(path)
    text = winpaths.guard(str(path))
    return None if text is None else Path(text)


def resolve_workdir(requested: str | Path, allowed_dirs: list[Path]) -> Path:
    """把请求的工作目录解析为真实路径，并确认它在白名单之内。

    先 ``resolve()`` 再比较，所以 ``..``、符号链接、相对路径都无法逃逸。
    """
    if not allowed_dirs:
        raise PolicyViolation(
            "未配置任何允许的文件夹（ALLOWED_DIRS 和 Mac 上的「允许的文件夹」都是空的），"
            "出于安全考虑拒绝执行任何任务",
            code=CODE_NO_ALLOWED_DIRS,
        )

    # ``~`` 一律在**这里**（服务端）展开成这台 Mac 的主目录：手机上的 ``~`` 是手机的，
    # App 必须原样发 ``~/code/foo``，不要自己展开（2026-11-28）。
    try:
        candidate = guarded_path(requested)
        if candidate is None:
            raise OSError("unsupported path form")
        resolved = candidate.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PolicyViolation(
            f"工作目录不存在或无法解析：{requested}", code=CODE_WORKDIR_MISSING
        ) from exc

    if not resolved.is_dir():
        raise PolicyViolation(
            f"工作目录不是一个目录：{resolved}", code=CODE_WORKDIR_NOT_DIR, path=resolved
        )
    if inside_install_dir(resolved):
        raise PolicyViolation(
            f"{resolved} 是 Ahoy 自己的安装文件夹，不能在里面工作", code=CODE_WORKDIR_IS_AHOY, path=resolved
        )

    for allowed in allowed_dirs:
        try:
            allowed_resolved = allowed.expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if contains(allowed_resolved, resolved):
            return resolved

    raise PolicyViolation(
        f"{resolved} 不在允许的工作目录白名单内", code=CODE_WORKDIR_NOT_ALLOWED, path=resolved
    )


def find_red_lines(text: str, *, windows: bool | None = None) -> list[str]:
    """在一段命令文本里找出所有红线操作，返回人话描述。

    ``windows``：再加上 Windows 的那一批（PowerShell / cmd 的写法，见 :mod:`task_server.winshell`）。
    不给 = 看这个进程跑在什么系统上；macOS / Linux 上默认不加，判断和以前一样。
    """
    hits: list[str] = []
    for pattern, description in RED_LINE_PATTERNS:
        if pattern.search(text) and description not in hits:
            hits.append(description)
    if os.name == "nt" if windows is None else windows:
        for description in winshell.find_red_lines(text):
            if description not in hits:
                hits.append(description)
    return hits


def path_allowed(path: str | Path, allowed_dirs: list[Path]) -> bool:
    """一个文件路径是否落在白名单目录（或例外目录）之内。

    **不要求路径已存在**：Write 的目标文件通常还没被创建，``resolve(strict=True)``
    会直接抛。用非严格 resolve —— 它照样会把 ``..`` 和已存在部分的符号链接
    折叠掉，够用。
    """
    candidate = guarded_path(path)
    if candidate is None:
        return False
    try:
        target = candidate.expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    # Windows：解析完还带着设备前缀或 ``..``（没折叠掉）的，不知道它到底指哪，不放。
    if os.name == "nt" and (winpaths.is_device_path(str(target)) or ".." in target.parts):
        return False
    # Ahoy 自己的程序文件：就算外面那一圈在名单里，也不放。
    if inside_install_dir(target):
        return False

    for allowed in (*allowed_dirs, *_path_exceptions()):
        try:
            allowed_resolved = allowed.expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if contains(allowed_resolved, target):
            return True
    return False


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    """一次执行的权限配置。

    ``escalations`` 那个字段没了：提权曾经是"批准之后带着放宽的工具集起一个新
    进程 resume"，而现在批准就是让阻塞中的回调返回 allow，同一个进程从原地
    继续，没有"下一轮该给哪些工具"这个问题。
    """

    workdir: Path
    allowed_tools: tuple[str, ...] = SAFE_TOOLS
    disallowed_tools: tuple[str, ...] = RED_LINE_TOOLS
    # hook 校验路径时用的白名单。为空表示只认 workdir 自己。
    allowed_dirs: tuple[Path, ...] = ()

    @property
    def dir_whitelist(self) -> list[Path]:
        return list(self.allowed_dirs) or [self.workdir]
