# SPDX-License-Identifier: AGPL-3.0-only
"""用户看得见、听得见的话：中文 + 英文（2026-11-28，见 docs/2026-11-28-英文支持.md）。

**只收「到得了用户那里」的字**：念出来的播报稿、权限请求的描述、网关原样转给 App
的回话和报错、给模型的那几句会影响它用什么语言回话的提示。日志、注释、异常里
只给开发者看的那些一律不进来——它们照旧写中文。

语言从哪来：网关在每个请求上带 ``X-Speech-Lang: en``（只有英文才带，中文什么都
不加，老网关和以前逐字节一样）；派活时另在请求体里带 ``lang``，存进任务——播报稿
是任务跑完时在这边拼好的，那时请求早就结束了，只能看任务自己记的语言。

``t(key, lang, **fmt)``：没有英文的条目退回中文，没有这个键直接 KeyError（漏写一个
键在测试里就红，不会悄悄念出一个键名）。
"""

from __future__ import annotations

LANG_ZH = "zh"
LANG_EN = "en"
LANGS = (LANG_ZH, LANG_EN)
DEFAULT_LANG = LANG_ZH

# 网关 → task-server 的请求头。名字和网关那边的 taskclient.LANG_HEADER 是同一个。
LANG_HEADER = "X-Speech-Lang"


def normalize_lang(raw: object) -> str:
    """``en`` / ``en-US`` / ``EN_gb`` → ``en``；别的（包括 None、乱填的）一律 ``zh``。

    只认英文这一个「非默认」：多认一种写法的代价是一行，认错的代价是用户听到一门
    他没选的语言。
    """
    if isinstance(raw, str):
        value = raw.strip().lower().replace("_", "-")
        if value == LANG_EN or value.startswith(LANG_EN + "-"):
            return LANG_EN
    return LANG_ZH


def is_en(lang: object) -> bool:
    return normalize_lang(lang) == LANG_EN


MESSAGES: dict[str, dict[str, str]] = {
    # ── 播报稿（summarize.py）──────────────────────────
    "reply_continues": {"zh": "后面还有，看屏幕吧。", "en": "There's more — check the screen."},
    "code_placeholder": {"zh": "（代码略，看屏幕）", "en": "(code omitted, see the screen)"},
    "table_placeholder": {"zh": "（表格略，看屏幕）", "en": "(table omitted, see the screen)"},
    "a_link": {"zh": "一个链接", "en": "a link"},
    "changed_one": {"zh": "改了 {name}", "en": "changed {name}"},
    "changed_few": {"zh": "改了 {names}", "en": "changed {names}"},
    "changed_many": {
        "zh": "改了 {names} 等 {count} 个文件",
        "en": "changed {names} and {more} more files",
    },
    "needs_confirm": {
        "zh": "任务需要你确认才能继续。{action}。要我继续吗？",
        "en": "The task needs your OK to continue. {action}. Shall I go ahead?",
    },
    "task_failed": {"zh": "任务没能完成。{reason}", "en": "The task couldn't be finished. {reason}"},
    "no_more_info": {"zh": "没有更多信息", "en": "no further details"},
    "task_done_changes": {"zh": "任务完成，{changes}。", "en": "Task done, {changes}."},
    "task_done_instruction": {"zh": "任务完成：{instruction}", "en": "Task done: {instruction}"},
    # ── 权限请求怎么描述（runner.describe_request / codex_runner）──
    "req_bash_hosts": {
        "zh": "执行命令 {command}，访问的是 {hosts}",
        "en": "run the command {command}, which reaches {hosts}",
    },
    "req_bash": {"zh": "执行命令 {command}", "en": "run the command {command}"},
    "req_web": {"zh": "访问网页 {host}", "en": "open the web page {host}"},
    "req_write": {"zh": "修改文件 {path}", "en": "modify the file {path}"},
    "req_plan": {"zh": "执行刚才那份计划", "en": "carry out the plan"},
    "req_tool_fallback": {"zh": "使用 {tool}：{fallback}", "en": "use {tool}: {fallback}"},
    "req_tool": {"zh": "使用 {tool}", "en": "use {tool}"},
    "req_network": {
        "zh": "访问网络 {host}，命令是 {command}",
        "en": "reach the network host {host}, with the command {command}",
    },
    "req_stdin": {
        "zh": "往正在运行的命令里输入内容：{command}",
        "en": "type input into the running command: {command}",
    },
    # ── 执行器收场（executor.py）────────────────────────
    "deny_announcement": {"zh": "好，不做了，等你的新指令。", "en": "OK, dropped. Waiting for your next instruction."},
    "timeout_announcement": {
        "zh": "等你批准等了半小时没人应，那件事停下了，等你的新指令。",
        "en": "Nobody answered the approval request for half an hour, so that task was stopped. Waiting for your next instruction.",
    },
    "cancel_announcement": {"zh": "好的，停下了。", "en": "OK, stopped."},
    "interrupted_announcement": {"zh": "好的，那件事就不做了。", "en": "OK, I won't do that then."},
    "plan_ready": {"zh": "计划出好了，要我执行吗？", "en": "The plan is ready. Shall I carry it out?"},
    "choice_dropped": {
        "zh": "{prompt}另外还有 {count} 个选项超过了按键上限，没能报出来。",
        "en": "{prompt} There are {count} more options beyond the keypad limit that I couldn't read out.",
    },
    "unknown_error": {"zh": "未知错误", "en": "unknown error"},
    "workdir_rejected": {"zh": "工作目录不被允许：{reason}", "en": "The working directory isn't allowed: {reason}"},
    "claude_bad_model": {
        "zh": "Claude 出错了：它不认模型名 {model}，换一个试试",
        "en": "Claude failed: it doesn't recognise the model name {model}. Try another one.",
    },
    "claude_missing": {
        "zh": "这台 Mac 上找不到 claude 命令行：先装 Claude Code（curl -fsSL https://claude.ai/install.sh | bash），"
        "装好后在 Mac 控制台「…」›「AI 接口」里点「重新检测」",
        "en": "Can't find the claude command line on this Mac. Install Claude Code first, "
        "then click Re-detect under … › AI providers in the Mac console.",
    },
    # Windows（2026-12-12）：正常情况下到不了这句——用户没装也有随 Ahoy 带的那份兜底。
    "claude_missing_windows": {
        "zh": "这台电脑上找不到能用的 Claude Code：在 PowerShell 里运行 irm https://claude.ai/install.ps1 | iex 安装，"
        "然后在 Ahoy 窗口的 Agent 一栏点 Re-check",
        "en": "Can't find a Claude Code program that can be used on this computer. In PowerShell, run "
        "irm https://claude.ai/install.ps1 | iex to install it, then press Re-check under Agent in the Ahoy window.",
    },
    # ── 给模型看的（影响它用什么语言回话）─────────────────
    "auto_choice": {
        "zh": "自动模式开着，用户不在电脑前，没有人能回答这个问题。"
        "你自己判断走哪一条，把任务做完，不要再问。"
        "最后用一句话说明你替用户选了哪一个、为什么——这句会被念给他听。",
        "en": "Auto mode is on and the user is away from the computer, so nobody can answer this question. "
        "Decide for yourself which way to go, finish the task, and don't ask again. "
        "At the end, say in one English sentence which option you picked for the user and why — it will be read aloud to them.",
    },
    "deny_confirm_model": {
        "zh": "用户拒绝了这一步，并终止了本次任务。不要尝试其他方法，也不要继续这件事；"
        "停在这里，等待用户的新指令。",
        "en": "The user rejected this step and ended the task. Don't try another approach and don't continue; "
        "stop here and wait for the user's next instruction.",
    },
    "deny_plan_model": {
        "zh": "用户否决了这份计划，并终止了本次任务。不要执行，也不要换一份计划再试；"
        "停在这里，等待用户的新指令。",
        "en": "The user rejected this plan and ended the task. Don't execute it and don't try another plan; "
        "stop here and wait for the user's next instruction.",
    },
    "deny_timeout_model": {
        "zh": "用户半小时没有回应这个请求，本次任务已终止。不要尝试其他方法；"
        "停在这里，等待用户的新指令。",
        "en": "The user didn't respond to this request for half an hour, so the task was ended. Don't try another approach; "
        "stop here and wait for the user's next instruction.",
    },
    "cancel_model": {
        "zh": "用户按住说话打断了你，要说一条新指令。立刻停下，这件事先不做了。",
        "en": "The user interrupted you to give a new instruction. Stop right now; drop this task for now.",
    },
    "interrupted_preface": {
        "zh": "（上一条指令还没做完，就被我按住说话打断了——那件事先停在那儿，"
        "除非我下面又提到它。下面是我的新指令。）",
        "en": "(I interrupted my previous instruction before it was finished — leave that where it is "
        "unless I mention it again below. Here is my new instruction.)",
    },
    "denied_preface": {
        "zh": "（上一条指令做到一半，要执行的一步被我拒绝了，那件事就此终止——除非我下面"
        "又提到它，不要补做，也不要换个办法接着做。下面是我的新指令。）",
        "en": "(Halfway through my previous instruction I rejected a step, so that task is over — unless I "
        "mention it again below, don't finish it or continue it another way. Here is my new instruction.)",
    },
    "timeout_preface": {
        "zh": "（上一条指令停在等我批准那一步，我没来得及回应，那件事已经终止——除非我下面"
        "又提到它，不要补做。下面是我的新指令。）",
        "en": "(My previous instruction stopped waiting for my approval and I didn't answer in time, so that task "
        "is over — unless I mention it again below, don't finish it. Here is my new instruction.)",
    },
    "no_vision_preface": {
        "zh": "（系统提示：用户随这句话发了 {count} 张图片，但这个会话用的 {name} 看不了图片，"
        "图片没有发给你。请在回答里先告诉用户「{name} 看不了图片，要看图请新开一个用 Claude 的会话」。）",
        "en": "(System note: the user sent {count} image(s) with this message, but {name}, which this session uses, "
        "can't read images, so they weren't passed to you. Start your reply by telling the user in English: "
        "\"{name} can't read images — start a new Claude session to send pictures.\")",
    },
    "codex_plan_approved": {
        "zh": "用户批准了你的计划。现在按计划开始执行，完成后照常用两三句中文总结。",
        "en": "The user approved your plan. Carry it out now, and when you're done summarise as usual in two or three short English sentences.",
    },
    # ── HTTP 回话（api.py，网关原样念 / 转给 App）──────────
    "no_running": {"zh": "现在没有在跑的任务。", "en": "No tasks are running right now."},
    "status_running": {"zh": "正在做：{instruction}", "en": "Working on: {instruction}"},
    "status_queued": {"zh": "还有 {count} 个排队", "en": "{count} more queued"},
    "status_waiting": {"zh": "{count} 个等你确认", "en": "{count} waiting for your OK"},
    "project_switched": {"zh": "好的，现在在 {name} 上工作。", "en": "OK, now working on {name}."},
    "dispatched": {
        "zh": "收到，我这就去办，完成之后回拨给你。",
        "en": "Got it, I'm on it. I'll call you back when it's done.",
    },
    "continuing": {
        "zh": "好的，我继续做，完成之后回拨给你。",
        "en": "OK, carrying on. I'll call you back when it's done.",
    },
    "nothing_to_stop": {"zh": "现在没有在做的事。", "en": "Nothing is in progress right now."},
    "auto_off": {
        "zh": "自动批准已关闭，之后需要授权时我会先问你。",
        "en": "Auto-approve is off. I'll ask you before anything that needs permission.",
    },
    "auto_on_plan_off": {"zh": "plan 模式已关。", "en": "Plan mode is now off. "},
    "auto_on_released": {
        "zh": "自动批准已打开，{note}顺便把等着的 {count} 个任务都放行了，完成之后回拨给你。",
        "en": "Auto-approve is on. {note}I also let the {count} waiting tasks go ahead; I'll call you back when they're done.",
    },
    "auto_on": {
        "zh": "自动批准已打开，{note}之后需要授权我就直接执行，不再问你。",
        "en": "Auto-approve is on. {note}From now on I'll go ahead without asking you.",
    },
    "plan_off": {
        "zh": "plan 模式已关闭，之后派活会直接动手。",
        "en": "Plan mode is off. New tasks will start right away.",
    },
    "plan_on_auto_off": {"zh": "自动批准已关。", "en": "Auto-approve is now off. "},
    "plan_on": {
        "zh": "plan 模式已开，{note}之后派活会先出计划念给你听，按 1 批准才会执行。",
        "en": "Plan mode is on. {note}New tasks will first get a plan read out to you; press 1 to approve it before anything runs.",
    },
    "waiting_confirm": {"zh": "有个任务在等你确认。", "en": "A task is waiting for your OK."},
    "waiting_decision": {"zh": "有个任务在等你决定。", "en": "A task is waiting for your decision."},
    "task_not_found": {"zh": "没有编号为 {task_id} 的任务", "en": "There's no task with id {task_id}"},
    "session_not_found": {"zh": "没有编号为 {session_id} 的会话", "en": "There's no session with id {session_id}"},
    "no_vision_upload": {
        "zh": "这个会话用的是 {name}，它看不了图片。要发图请新开一个用 Claude（或 Kimi / DeepSeek）的会话。",
        "en": "This session uses {name}, which can't read images. To send pictures, start a new session with Claude (or Kimi / DeepSeek).",
    },
    "image_sent_already": {"zh": "这张图已经跟着话发出去了", "en": "That image has already been sent with a message"},
    "image_gone": {"zh": "这张图已经不在了", "en": "That image no longer exists"},
    "diff_gone": {"zh": "没有这份 diff", "en": "That diff doesn't exist"},
    # ── 按 3 听进度（progress.py）────────────────────────
    "progress_idle": {"zh": "现在没有在做的事。", "en": "Nothing is in progress right now."},
    "progress_others": {
        "zh": "另外还有 {count} 个别的会话在等你。",
        "en": "{count} other session(s) are also waiting for you.",
    },
    "progress_plan": {"zh": "计划写好了，在等你批准。", "en": "The plan is written and waiting for your approval."},
    "progress_choice": {"zh": "有个问题在等你选：{what}。", "en": "A question is waiting for your choice: {what}."},
    "progress_choice_bare": {"zh": "有个问题在等你选。", "en": "A question is waiting for your choice."},
    "progress_confirm": {"zh": "在等你批准：{what}。", "en": "Waiting for your approval: {what}."},
    "progress_confirm_bare": {"zh": "有个操作在等你批准。", "en": "An action is waiting for your approval."},
    "progress_waiting_many": {
        "zh": "这个会话一共有 {count} 个在等你。",
        "en": " {count} things in this session are waiting for you.",
    },
    "progress_running": {"zh": "正在做：{what}。", "en": "Working on: {what}."},
    "progress_for": {"zh": "做了{duration}。", "en": " Running for {duration}."},
    "progress_step": {"zh": "刚才{step}。", "en": " Just now: {step}."},
    "progress_queued_after": {"zh": "后面还有 {count} 个排队。", "en": " {count} more queued after it."},
    "progress_queued": {
        "zh": "你的活在排队，还没开始：{what}。",
        "en": "Your task is queued and hasn't started yet: {what}.",
    },
    "progress_queued_many": {"zh": "一共 {count} 个在排队。", "en": " {count} queued in total."},
    "progress_failed": {
        "zh": "刚才那件事出错了：{what}。汇报还没听。",
        "en": "The last task failed: {what}. You haven't heard the report yet.",
    },
    "progress_done": {
        "zh": "刚做完：{what}。汇报还没听。",
        "en": "Just finished: {what}. You haven't heard the report yet.",
    },
    "duration_lt_minute": {"zh": "不到一分钟", "en": "less than a minute"},
    "duration_minutes": {"zh": "{minutes} 分钟", "en": "{minutes} min"},
    "duration_hours": {"zh": "{hours} 小时", "en": "{hours} h"},
    "duration_hours_minutes": {"zh": "{hours} 小时 {minutes} 分钟", "en": "{hours} h {minutes} min"},
    "step_bash": {"zh": "在执行命令 {detail}", "en": "running the command {detail}"},
    "step_bash_bare": {"zh": "在执行命令", "en": "running a command"},
    "step_read": {"zh": "在读文件 {name}", "en": "reading the file {name}"},
    "step_read_bare": {"zh": "在读文件", "en": "reading a file"},
    "step_edit": {"zh": "在改文件 {name}", "en": "editing the file {name}"},
    "step_edit_bare": {"zh": "在改文件", "en": "editing a file"},
    "step_write": {"zh": "在写文件 {name}", "en": "writing the file {name}"},
    "step_write_bare": {"zh": "在写文件", "en": "writing a file"},
    "step_search": {"zh": "在搜代码", "en": "searching the code"},
    "step_web": {"zh": "在网上查资料", "en": "looking things up online"},
    "step_agent": {"zh": "在派一个子任务", "en": "starting a sub-task"},
    "step_todo": {"zh": "在排计划", "en": "planning the steps"},
    "step_tool": {"zh": "在用工具 {name}", "en": "using the tool {name}"},
    # ── 第三方接口出错（providers.py）──────────────────────
    "provider_failed": {"zh": "{name} 出错了：{reason}", "en": "{name} failed: {reason}"},
    "provider_bad_model": {"zh": "它不认模型名 {model}", "en": "it doesn't recognise the model name {model}"},
    # ── 选项目（2026-11-28，docs/2026-11-28-选项目.md）──────
    "proj_not_allowed": {
        "zh": "{name} 不在允许的文件夹里。可以点「申请」，让 Mac 上的你决定要不要放行。",
        "en": "{name} isn't in the allowed folders. Tap \"Request access\" and the Mac will ask you to approve it.",
    },
    "proj_missing": {
        "zh": "找不到这个项目：{name}（可能已经移走或删掉了）",
        "en": "Can't find this project: {name} (it may have been moved or deleted).",
    },
    "proj_not_dir": {"zh": "{name} 不是一个文件夹", "en": "{name} isn't a folder"},
    "proj_unknown_id": {
        "zh": "这个项目不在列表里了，请刷新项目列表再选",
        "en": "That project isn't in the list any more. Refresh the project list and pick again.",
    },
    "proj_no_allowed_dirs": {
        "zh": "这台 Mac 上还没有任何允许的文件夹。请在 Mac 控制台的「允许的文件夹」里添加一个。",
        "en": "No folders are allowed on this Mac yet. Add one in the Mac console under \"Allowed folders\".",
    },
    "proj_not_absolute": {
        "zh": "工作目录要写完整路径（以 / 或 ~ 开头）：{name}",
        "en": "The working directory must be a full path (starting with / or ~): {name}",
    },
    "access_forbidden": {
        "zh": "这个位置太敏感（系统目录、主目录本身、密钥目录等），不能申请",
        "en": "That location is too sensitive (system folders, the home folder itself, key folders…) and can't be requested.",
    },
    "access_too_many": {
        "zh": "已经有好几个申请在等 Mac 上的你处理了，先别再申请",
        "en": "Several requests are already waiting for you on the Mac. Please wait.",
    },
    "access_cooldown": {
        "zh": "刚被拒绝过，过一会儿再申请 {name}",
        "en": "That was just denied. Try requesting {name} again in a moment.",
    },
    "access_rate": {"zh": "申请太频繁了，稍后再试", "en": "Too many requests — try again shortly."},
    "access_pending": {
        "zh": "已经通知 Mac，等你在 Mac 上点「允许」",
        "en": "The Mac has been notified. Waiting for you to approve it there.",
    },
    "access_already": {"zh": "{name} 已经在允许的文件夹里", "en": "{name} is already in the allowed folders."},
    "access_allowed_once": {
        "zh": "已允许在 {name} 工作一次",
        "en": "Allowed to work in {name} once.",
    },
    "access_added": {"zh": "已把 {name} 加入允许的文件夹", "en": "{name} was added to the allowed folders."},
    "access_denied": {"zh": "Mac 上拒绝了对 {name} 的访问", "en": "Access to {name} was denied on the Mac."},
    "access_expired": {
        "zh": "对 {name} 的申请超时了，没人处理",
        "en": "The request for {name} timed out with no answer.",
    },
    "allow_path_missing": {"zh": "这个文件夹不存在：{name}", "en": "That folder doesn't exist: {name}"},
    "allow_path_not_dir": {"zh": "这不是一个文件夹：{name}", "en": "That isn't a folder: {name}"},
    "allow_path_no_access": {
        "zh": "任务服务没有权限读这个文件夹：{name}。它要是在「桌面」「文稿」「下载」里，"
        "到「系统设置 › 隐私与安全性 › 文件与文件夹」里允许 Ahoy 访问，再加一次。",
        "en": "The task service isn't allowed to read this folder: {name}. If it's in Desktop, Documents "
        "or Downloads, allow Ahoy under System Settings › Privacy & Security › Files and Folders, then add it again.",
    },
    "allow_path_root": {"zh": "不能把根目录 / 加进来", "en": "The root folder / can't be added."},
    "allow_path_home": {
        "zh": "不能把主目录本身（或它的上层）加进来，请选里面的某个项目文件夹",
        "en": "The home folder itself (or anything above it) can't be added. Pick a project folder inside it.",
    },
    "allow_path_system": {"zh": "系统目录不能加：{name}", "en": "System folders can't be added: {name}"},
    "allow_path_sensitive": {
        "zh": "这里放着密钥或系统数据，不能加：{name}",
        "en": "This holds keys or system data and can't be added: {name}",
    },
    "allow_path_broad": {
        "zh": "{name} 范围很大，里面什么都有。确认要整个放开吗？",
        "en": "{name} is very broad and contains everything. Are you sure you want to allow all of it?",
    },
    "allow_from_env": {
        "zh": "{name} 是在 .env 里配的，只能改 .env 再重启",
        "en": "{name} comes from .env and can only be changed there (then restart).",
    },
    "allow_not_listed": {"zh": "{name} 不在名单里", "en": "{name} isn't in the list."},
    "console_forbidden": {
        "zh": "这个操作只能在这台 Mac 的控制台上做",
        "en": "This can only be done from the console on this Mac.",
    },
}


import re as _re

_WHAT_EN = {"图片": "The image", "缩略图": "The thumbnail"}

# task-server 自己拼的 4xx ``detail``（网关原样转给 App）里图片那几句（images.py / store.py）。
_DETAIL_EN: tuple[tuple[_re.Pattern[str], str], ...] = (
    (_re.compile(r"^一次最多带 (?P<n>\d+) 张图$"), "You can attach at most {n} images at a time"),
    (_re.compile(r"^(?P<what>图片|缩略图)是空的$"), "{what} is empty"),
    (_re.compile(r"^(?P<what>图片|缩略图)太大了$"), "{what} is too large"),
    (_re.compile(r"^(?P<what>图片|缩略图)不是合法的 base64$"), "{what} isn't valid base64"),
    (_re.compile(r"^(?P<what>图片|缩略图)不是 JPEG 格式$"), "{what} isn't a JPEG"),
    (_re.compile(r"^图片尺寸不对$"), "The image dimensions are wrong"),
)


def localize_detail(message: str, lang: object = DEFAULT_LANG) -> str:
    """几句已知的中文报错 → 英文。中文、认不出来的原样给。"""
    if not is_en(lang):
        return message
    for pattern, english in _DETAIL_EN:
        match = pattern.match(message)
        if match:
            fields = {k: _WHAT_EN.get(v, v) for k, v in match.groupdict().items()}
            return english.format(**fields)
    return message


def t(key: str, lang: object = DEFAULT_LANG, **fmt: object) -> str:
    """取一句话。``lang`` 不是 en 就是中文；英文缺了退回中文。"""
    entry = MESSAGES[key]
    text = entry.get(normalize_lang(lang)) or entry[LANG_ZH]
    return text.format(**fmt) if fmt else text
