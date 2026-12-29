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
    "reply_continues": {"zh": "后面还有，看屏幕吧。", "en": "There's more. See the screen."},
    "code_placeholder": {"zh": "（代码略，看屏幕）", "en": "(code omitted, see the screen)"},
    "table_placeholder": {"zh": "（表格略，看屏幕）", "en": "(table omitted, see the screen)"},
    "a_link": {"zh": "一个链接", "en": "a link"},
    "changed_one": {"zh": "改了 {name}", "en": "changed {name}"},
    "changed_few": {"zh": "改了 {names}", "en": "changed {names}"},
    "changed_many": {
        "zh": "改了 {names} 等 {count} 个文件",
        "en": "changed {names} and {more} more files",
        "en_one": "changed {names} and one more file",
        "one_if": "more",
    },
    "needs_confirm": {
        "zh": "任务需要你确认才能继续。{action}。要我继续吗？",
        "en": "The task needs your approval. The agent wants to {action}. Shall I go ahead?",
    },
    "task_failed": {"zh": "任务没能完成。{reason}", "en": "The task couldn't be finished. {reason}"},
    "no_more_info": {"zh": "没有更多信息", "en": "There are no further details."},
    "task_done_changes": {"zh": "任务完成，{changes}。", "en": "Task done, {changes}."},
    "task_done_instruction": {"zh": "任务完成：{instruction}", "en": "Task done: {instruction}"},
    # ── 权限请求怎么描述（runner.describe_request / codex_runner）──
    "req_bash_hosts": {
        "zh": "执行命令 {command}，访问的是 {hosts}",
        "en": "run the command {command}, which reaches {hosts}",
    },
    "req_bash": {"zh": "执行命令 {command}", "en": "run the command {command}"},
    "req_web": {"zh": "访问网页 {host}", "en": "open the web page {host}"},
    "req_write": {"zh": "修改文件 {path}", "en": "change the file {path}"},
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
    "deny_announcement": {"zh": "好，不做了，等你的新指令。", "en": "OK, I won't do that. Waiting for your next instruction."},
    "timeout_announcement": {
        "zh": "等你批准等了半小时没人应，那件事停下了，等你的新指令。",
        "en": "Nobody answered the request for approval for half an hour, so I stopped that task. Waiting for your next instruction.",
    },
    "cancel_announcement": {"zh": "好的，停下了。", "en": "OK, stopped."},
    "interrupted_announcement": {"zh": "好的，那件事就不做了。", "en": "OK, I won't do that then."},
    "plan_ready": {"zh": "计划出好了，要我执行吗？", "en": "The plan is ready. Shall I carry it out?"},
    "choice_dropped": {
        "zh": "{prompt}另外还有 {count} 个选项超过了按键上限，没能报出来。",
        "en": "{prompt} There are {count} more options than the keypad has keys for, so I couldn't read them out.",
        "en_one": "{prompt} There is one more option than the keypad has keys for, so I couldn't read it out.",
    },
    "unknown_error": {"zh": "未知错误", "en": "Something went wrong, and the agent gave no details."},
    "workdir_rejected": {"zh": "工作目录不被允许：{reason}", "en": "This folder can't be used. {reason}"},
    "claude_bad_model": {
        "zh": "Claude 出错了：它不认模型名 {model}，换一个试试",
        "en": "Claude doesn't recognize the model name {model}. Choose another model.",
    },
    "claude_missing": {
        "zh": "这台 Mac 上找不到 claude 命令行：先装 Claude Code（curl -fsSL https://claude.ai/install.sh | bash），"
        "装好后在 Mac 控制台「…」›「AI 接口」里点「重新检测」",
        "en": "Claude Code isn't installed on this Mac. Install it, then open AI Providers "
        "in the Mac console and click Check Again.",
    },
    # Windows：用户没装 Claude Code，或者装的那份起不了（npm 装的时候没跑安装脚本）。Ahoy 自己不带。
    "claude_missing_windows": {
        "zh": "这台电脑上找不到能用的 Claude Code：在 PowerShell 里运行 irm https://claude.ai/install.ps1 | iex 安装，"
        "然后在 Ahoy 窗口的 Agent 一栏点「重新检查」",
        "en": "Ahoy can't find a Claude Code it can use on this computer. Install it in PowerShell with "
        "irm https://claude.ai/install.ps1 | iex, then press Check Again in the Agent section of the Ahoy window.",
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
    "status_waiting": {"zh": "{count} 个等你确认", "en": "{count} waiting for your approval"},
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
        "en": "Auto-approve is on. {note}I also let the {count} waiting tasks go ahead. I'll call you back when they're done.",
        "en_one": "Auto-approve is on. {note}I also let the waiting task go ahead. I'll call you back when it's done.",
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
        "en": "Plan mode is on. {note}For each new task I'll read you a plan first. Nothing runs until you press 1 to approve it.",
    },
    "waiting_confirm": {"zh": "有个任务在等你确认。", "en": "A task is waiting for your approval."},
    "waiting_decision": {"zh": "有个任务在等你决定。", "en": "A task is waiting for your decision."},
    "task_not_found": {"zh": "没有编号为 {task_id} 的任务", "en": "That task no longer exists."},
    "session_not_found": {"zh": "没有编号为 {session_id} 的会话", "en": "That session no longer exists."},
    "no_vision_upload": {
        "zh": "这个会话用的是 {name}，它看不了图片。要发图请新开一个用 Claude（或 Kimi / DeepSeek）的会话。",
        "en": "This session uses {name}, which can't read images. To send pictures, start a new session with Claude (or Kimi / DeepSeek).",
    },
    "image_sent_already": {"zh": "这张图已经跟着话发出去了", "en": "That image was already sent with a message."},
    "image_gone": {"zh": "这张图已经不在了", "en": "That image no longer exists."},
    "diff_gone": {"zh": "没有这份 diff", "en": "The details of that change are no longer available."},
    # ── 按 3 听进度（progress.py）────────────────────────
    "progress_idle": {"zh": "现在没有在做的事。", "en": "Nothing is in progress right now."},
    "progress_others": {
        "zh": "另外还有 {count} 个别的会话在等你。",
        "en": "{count} other sessions are also waiting for you.",
        "en_one": "One other session is also waiting for you.",
    },
    "progress_plan": {"zh": "计划写好了，在等你批准。", "en": "The plan is written and waiting for your approval."},
    "progress_choice": {"zh": "有个问题在等你选：{what}。", "en": "A question is waiting for your choice: {what}."},
    "progress_choice_bare": {"zh": "有个问题在等你选。", "en": "A question is waiting for your choice."},
    "progress_confirm": {"zh": "在等你批准：{what}。", "en": "Waiting for your approval: {what}."},
    "progress_confirm_bare": {"zh": "有个操作在等你批准。", "en": "An action is waiting for your approval."},
    "progress_waiting_many": {
        "zh": "这个会话一共有 {count} 个在等你。",
        "en": " {count} requests in this session are waiting for you.",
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
    "duration_minutes": {"zh": "{minutes} 分钟", "en": "{minutes} minutes", "en_one": "one minute", "one_if": "minutes"},
    "duration_hours": {"zh": "{hours} 小时", "en": "{hours} hours", "en_one": "one hour", "one_if": "hours"},
    "duration_hours_minutes": {"zh": "{hours} 小时 {minutes} 分钟", "en": "{hours} hours {minutes} minutes",
                               "en_one": "one hour {minutes} minutes", "one_if": "hours"},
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
    "provider_failed": {"zh": "{name} 出错了：{reason}", "en": "{name} reported a problem: {reason}"},
    "provider_bad_model": {"zh": "它不认模型名 {model}", "en": "it doesn't recognize the model name {model}"},
    # ── 选项目（2026-11-28，docs/2026-11-28-选项目.md）──────
    "proj_not_allowed": {
        "zh": "{name} 不在允许的文件夹里。可以点「申请」，让 Mac 上的你决定要不要放行。",
        "en": "{name} isn't in the allowed folders. Tap Request Access, then approve it on the Mac.",
    },
    "proj_missing": {
        "zh": "找不到这个项目：{name}（可能已经移走或删掉了）",
        "en": "The project {name} can't be found. It may have been moved or deleted.",
    },
    "proj_not_dir": {"zh": "{name} 不是一个文件夹", "en": "{name} isn't a folder."},
    "proj_unknown_id": {
        "zh": "这个项目不在列表里了，请刷新项目列表再选",
        "en": "That project isn't in the list any more. Refresh the project list and pick again.",
    },
    "proj_no_allowed_dirs": {
        "zh": "这台 Mac 上还没有任何允许的文件夹。请在 Mac 控制台的「允许的文件夹」里添加一个。",
        "en": "No folders are allowed on this Mac yet. Add one under Allowed Folders in the Mac console.",
    },
    "proj_not_absolute": {
        "zh": "工作目录要写完整路径（以 / 或 ~ 开头）：{name}",
        "en": "The working directory must be a full path (starting with / or ~): {name}",
    },
    "access_forbidden": {
        "zh": "这个位置太敏感（系统目录、主目录本身、密钥目录等），不能申请",
        "en": "Access to that location can't be requested. System folders, the home folder itself and folders that hold keys are never allowed.",
    },
    "access_too_many": {
        "zh": "已经有好几个申请在等 Mac 上的你处理了，先别再申请",
        "en": "Several requests are already waiting for you on the Mac. Answer those first.",
    },
    "access_cooldown": {
        "zh": "刚被拒绝过，过一会儿再申请 {name}",
        "en": "That was just denied. Try requesting {name} again in a moment.",
    },
    "access_rate": {"zh": "申请太频繁了，稍后再试", "en": "Too many requests. Try again in a moment."},
    "access_pending": {
        "zh": "已经通知 Mac，等你在 Mac 上点「允许」",
        "en": "The request is on the Mac. Approve it there.",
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
        "en": "Ahoy isn't allowed to read this folder: {name}. If it's in Desktop, Documents "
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
    "allow_path_ahoy": {
        "zh": "这是 Ahoy 自己的安装文件夹，不能加：{name}",
        "en": "This is the folder Ahoy is installed in and can't be added: {name}",
    },
    "allow_path_broad": {
        "zh": "{name} 范围很大，里面什么都有。确认要整个放开吗？",
        "en": "{name} is a wide folder. The agent could read and change everything in it. Allow the whole folder?",
    },
    "allow_from_env": {
        "zh": "{name} 是在 .env 里配的，只能改 .env 再重启",
        "en": "{name} is set in the .env settings file. Change it there, then restart Ahoy.",
    },
    "allow_not_listed": {"zh": "{name} 不在名单里", "en": "{name} isn't in the list."},
    "console_forbidden": {
        "zh": "这个操作只能在这台 Mac 的控制台上做",
        "en": "This can only be done from the console on this Mac.",
    },

    # ── Windows 上换一种说法的（2026-12-12）：``t`` 在 Windows 上先找 ``<键>_windows``。
    # Windows 上没有「Mac 控制台」，电脑上批不了文件夹申请，登录靠在 PowerShell 里敲命令。
    "proj_not_allowed_windows": {
        "zh": "{name} 不在允许的文件夹里。到电脑上的 Ahoy 窗口，在「允许的文件夹」里添加它。",
        "en": "{name} isn't in the allowed folders. Add it under Allowed Folders in the Ahoy window on the computer.",
    },
    "proj_no_allowed_dirs_windows": {
        "zh": "这台电脑上还没有任何允许的文件夹。请在 Ahoy 窗口的「允许的文件夹」里添加一个。",
        "en": "No folders are allowed on this computer yet. Add one under Allowed Folders in the Ahoy window.",
    },
    "access_pending_windows": {
        "zh": "申请已经记下了，但 Windows 上还不能在电脑上批准：请到 Ahoy 窗口的「允许的文件夹」里添加这个文件夹。",
        "en": "The request was recorded, but it can't be approved on Windows yet. Add the folder under Allowed Folders in the Ahoy window.",
    },
    # ── 任务出错的原因（runner / codex_runner / store，会进播报稿）────────
    "claude_error": {"zh": "claude 返回错误", "en": "Claude Code reported an error."},
    "task_timeout": {
        "zh": "任务执行超过 {seconds} 秒，已中止",
        "en": "The task ran for more than {minutes} minutes, so I stopped it.",
    },
    "codex_exited": {
        "zh": "codex app-server 意外退出了 {tail}",
        "en": "Codex stopped unexpectedly. {tail}",
    },
    "codex_turn_failed": {"zh": "Codex 这一回合失败了", "en": "Codex couldn't finish this turn."},
    "codex_start_failed": {"zh": "codex app-server 起不来：{error}", "en": "Codex couldn't be started. {error}"},
    # 以「Codex 」开头：providers.describe_failure 看到就原样用，不再套「Codex (GPT) 出错了」。
    "codex_unreachable": {
        "zh": "Codex 连不上 OpenAI 的服务器，看看这台电脑的网络或代理",
        "en": "Codex couldn't reach OpenAI's servers. Check this computer's network or proxy.",
    },
    "codex_no_thread": {"zh": "Codex 没给出对话 id", "en": "Codex didn't start a conversation."},
    "restart_error": {"zh": "服务重启，任务被中断", "en": "Ahoy restarted, so the task was interrupted."},
    "restart_announcement": {
        "zh": "有个任务因为服务重启中断了，可能只做了一半，需要的话再派一次。",
        "en": "A task was interrupted because Ahoy restarted. It may be half done. Give it again if you still need it.",
    },
    # ── 写给模型看的工具结果、拒绝理由（也会出现在会话记录里）──────────
    "user_denied": {"zh": "用户拒绝了这个操作", "en": "The user denied this action."},
    "user_denied_change": {"zh": "用户拒绝了这个改动", "en": "The user denied this change."},
    "user_no_answer": {"zh": "用户没有回答这个问题", "en": "The user didn't answer this question."},
    "truncated_mark": {"zh": "…（已截断）", "en": "… (truncated)"},
    "outside_allowed": {"zh": "{path} 不在允许的目录白名单内", "en": "{path} is outside the allowed folders."},
    "red_line": {
        "zh": "这是不允许自动执行的操作（{what}）",
        "en": "This kind of action is never run from Ahoy ({what}).",
    },
    "command_unfinished": {"zh": "命令没有跑完", "en": "The command didn't finish."},
    "file_updated": {"zh": "文件已更新", "en": "File updated."},
    "patch_failed": {"zh": "补丁没打上", "en": "The change couldn't be applied."},
    "patch_unknown": {"zh": "不知道这个补丁要改哪些文件", "en": "Ahoy can't tell which files this change touches."},
    "plan_mode_readonly": {
        "zh": "现在是计划模式，只出计划、不改文件",
        "en": "Plan mode is on: write the plan, don't change files.",
    },
    "plan_approved_result": {"zh": "用户批准了计划", "en": "The user approved the plan."},
    "plan_denied_result": {"zh": "用户没批准这份计划", "en": "The user didn't approve this plan."},
    "service_closing": {"zh": "服务正在关闭", "en": "Ahoy is shutting down."},
    # 红线的几类（policy.RED_LINE_PATTERNS / winshell）。键是中文原文：加一类漏了英文，测试就红。
    # ── Codex 的权限请求怎么描述（codex_runner）────────────────
    "req_delete": {"zh": "删除文件 {names}", "en": "delete the file {names}"},
    "req_delete_few": {"zh": "删除文件 {names}", "en": "delete the files {names}"},
    "req_delete_many": {
        "zh": "删除文件 {names}等 {count} 个文件",
        "en": "delete {count} files, including {names}",
    },
    "req_codex_network": {"zh": "让 Codex 联网：{reason}", "en": "let Codex use the network: {reason}"},
    "req_codex_network_bare": {"zh": "让 Codex 联网", "en": "let Codex use the network"},
    # ── 图片（images.py / api.py / agent_images.py）────────────
    "image_store_missing": {
        "zh": "这个任务服务没有存图片的地方",
        "en": "Images can't be saved on this computer.",
    },
    "image_store_failed": {
        "zh": "图片存不下来（磁盘写不进去）",
        "en": "The image couldn't be saved. The disk on the computer may be full.",
    },
    "no_local_login": {
        "zh": "这一家不是本机登录的，没有「连接」",
        "en": "This provider doesn't sign in on this computer, so there is nothing to connect.",
    },
    # ── 改动（diffs.py）───────────────────────────────
    "diff_hidden": {"zh": "（敏感文件，内容已隐藏）", "en": "(sensitive file, contents hidden)"},
    "diff_bulk_count": {"zh": "{count} 个文件", "en": "{count} files", "en_one": "one file"},
    "diff_bulk_many": {"zh": "很多文件", "en": "many files"},
}


import os as _os
import re as _re

# ── 在 Windows 上换个说法（2026-12-12）────────────────────────
# 目录里的句子是照 macOS 写的（「Mac」「Mac 控制台」）。在 Windows 上：有 ``<键>_windows`` 的用那一条；
# 没有的把这几个词换掉。只换**模板**，不碰填进去的值（一个叫 Mac 的项目照旧叫 Mac）。
# 测试改这个变量来看两边的说法。
WINDOWS = _os.name == "nt"

_WINDOWS_WORDS: dict[str, tuple[tuple[_re.Pattern[str], str], ...]] = {
    LANG_EN: (
        (_re.compile(r"\bthe Mac console\b"), "the Ahoy window"),
        (_re.compile(r"\bMac console\b"), "Ahoy window"),
        (_re.compile(r"\bSystem Settings › Privacy & Security › Files and Folders\b"), "Windows settings"),
        (_re.compile(r"\bMac\b"), "computer"),
    ),
    LANG_ZH: (
        (_re.compile(r"Mac 控制台"), "Ahoy 窗口"),
        (_re.compile(r" ?Mac ?"), "电脑"),
    ),
}


def for_this_computer(text: str, lang: object = DEFAULT_LANG) -> str:
    """一句照 macOS 写的话 → 这台电脑上该说的。macOS 上原样返回。"""
    if not WINDOWS:
        return text
    for pattern, word in _WINDOWS_WORDS[normalize_lang(lang)]:
        text = pattern.sub(word, text)
    return text


def t(key: str, lang: object = DEFAULT_LANG, **fmt: object) -> str:
    """取一句话。``lang`` 不是 en 就是中文；英文缺了退回中文。

    英文的单数：条目里有 ``en_one`` 时，``one_if`` 指的那个参数（默认 ``count``）等于 1 就用它
    （「one more file」而不是「1 more files」）。
    """
    entry = MESSAGES[key]
    which = normalize_lang(lang)
    if WINDOWS:
        entry = MESSAGES.get(f"{key}_windows", entry)
    text = None
    if which == LANG_EN and "en_one" in entry and fmt.get(entry.get("one_if", "count")) == 1:
        text = entry["en_one"]
    text = text or entry.get(which) or entry[LANG_ZH]
    if WINDOWS:
        text = for_this_computer(text, which)
    return text.format(**fmt) if fmt else text


# ── 名字和标签（模型、强度、AI 接口）──────────────────────────
# 这些是**数据**：内置表里写的是中文（``Opus（最新）``、「高」、「智谱 GLM」），存进会话、
# 推给所有设备。英文在出口那一刻换：HTTP 回话看请求头（``api.py``），事件流上的会话视图
# 由网关按每条连接的语言换（``voice_gateway.i18n.localize_session``，两边的表是同一份）。

EFFORT_EN: dict[str, str] = {
    # 和 iPhone App 那一侧定下的叫法一致：No thinking / Minimal / Low / Medium / High / Extra high / Max / Ultra / Persistent。
    "none": "No thinking",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra high",
    "max": "Max",
    "ultra": "Ultra",
    "persistent": "Persistent",
}
EFFORT_ZH: dict[str, str] = {
    "none": "不思考", "minimal": "最低", "low": "低", "medium": "中", "high": "高",
    "xhigh": "极高", "max": "最高", "ultra": "超高", "persistent": "持续",
}
_EFFORT_ZH_TO_EN = {zh: EFFORT_EN[key] for key, zh in EFFORT_ZH.items()}

# 接口的名字、控制台上那一行的说明。键是中文原文。
NAMES_EN: dict[str, str] = {
    "智谱 GLM": "Zhipu GLM",
    "通义千问": "Qwen",
    "自定义": "Custom",
    "用这台 Mac 上 claude 登录的账号": "Uses the account Claude Code is signed in with on this Mac",
    "百炼控制台申请（北京地域）": "Get a key in the Bailian console (Beijing region)",
    "任何 Anthropic 兼容的地址": "Any Anthropic-compatible address",
    "platform.openai.com 申请（可选；不填就用本机 codex login 的 ChatGPT 账号）":
        "Get a key at platform.openai.com (optional: without one, Codex uses the ChatGPT account it is signed in with here)",
    # local_cli：命令行是哪来的、登的是什么账号。
    "Claude 桌面版自带": "comes with the Claude desktop app",
    "Codex 桌面版自带": "comes with the Codex desktop app",
    "npm 全局": "npm global install",
    "配置": "settings",
    "Console 账号": "Console account",
    "ChatGPT 账号": "ChatGPT account",
    "已登录": "Signed in",
    "跟随 Codex 默认": "Codex default",
}
_NAME_PATTERNS_EN: tuple[tuple[_re.Pattern[str], str], ...] = (
    (_re.compile(r"^(?P<x>\S+) 申请$"), "Get a key at {x}"),
    (_re.compile(r"^(?P<x>.+) 账号$"), "{x} account"),
)

# 模型名后面那几种括号说明。
_MODEL_SUFFIX_EN: tuple[tuple[str, str], ...] = (
    ("（最新，经 OpenRouter）", " (latest, via OpenRouter)"),
    ("（最新）", " (latest)"),
    ("（1M 上下文）", " (1M context)"),
)
_FULLWIDTH_PARENS = _re.compile(r"（([^（）]*)）")


def effort_name(effort: object, lang: object = DEFAULT_LANG) -> str:
    """强度的名字。没收录的档位原样给（那家新加的档，名字就是它的 id）。"""
    if not isinstance(effort, str) or not effort:
        return ""
    return (EFFORT_EN if is_en(lang) else EFFORT_ZH).get(effort, effort)


def localize_effort_label(label: object, lang: object = DEFAULT_LANG) -> str:
    """一个已经写成中文的强度名（「高」）→ 这门语言的。"""
    text = label if isinstance(label, str) else ""
    return _EFFORT_ZH_TO_EN.get(text, text) if is_en(lang) else text


def localize_name(name: object, lang: object = DEFAULT_LANG) -> str:
    """接口名、说明、账号这类短标签。中文、没收录的（用户自己起的名字）原样给。"""
    text = name if isinstance(name, str) else ""
    if not is_en(lang) or not text:
        return text
    if text in NAMES_EN:
        return for_this_computer(NAMES_EN[text], lang)
    for pattern, english in _NAME_PATTERNS_EN:
        match = pattern.match(text)
        if match:
            return english.format(**{k: NAMES_EN.get(v, v) for k, v in match.groupdict().items()})
    return text


def localize_model_name(name: object, lang: object = DEFAULT_LANG) -> str:
    """``Opus（最新）`` → ``Opus (latest)``。在线拿到的名字本来就不是中文，原样过。"""
    text = name if isinstance(name, str) else ""
    if not is_en(lang) or "（" not in text:
        return text
    for zh, en in _MODEL_SUFFIX_EN:
        text = text.replace(zh, en)
    return _FULLWIDTH_PARENS.sub(lambda m: f" ({m.group(1)})", text)


def localize_models(view: dict, lang: object = DEFAULT_LANG) -> dict:
    """``GET /providers/{id}/models`` 的回答，名字和强度换成这门语言的。中文原样返回同一个对象。"""
    if not is_en(lang):
        return view
    models = []
    for row in view.get("models") or []:
        row = dict(row)
        row["name"] = localize_model_name(row.get("name"), lang)
        row["efforts"] = [
            {**e, "label": effort_name(e.get("id"), lang)} for e in row.get("efforts") or []
        ]
        models.append(row)
    return {**view, "models": models}


def localize_session(view: dict, lang: object = DEFAULT_LANG) -> dict:
    """会话视图里给人看的那两个字段：接口名、强度名。"""
    if not is_en(lang):
        return view
    out = dict(view)
    if "provider_name" in out:
        out["provider_name"] = localize_name(out["provider_name"], lang)
    if "effort_label" in out:
        out["effort_label"] = (
            effort_name(out.get("effort"), lang) or localize_effort_label(out["effort_label"], lang)
        )
    return out


# ── 已经拼成中文的整句 → 英文 ────────────────────────────────
# 抛异常的地方（allowlist、providers、models、images、local_cli……）不知道请求的语言，写的是中文；
# 英文在出口换：``localize_detail(str(exc), lang)``。**认不出的原样给**（宁可漏一句中文，也不把
# 一句话换错）。``tests/test_i18n_catalogue.py`` 逐条查：每张表的每个中文原文都有英文、英文里没有中文。

_WHAT_EN = {"图片": "The image", "缩略图": "The thumbnail"}

# 红线的几类（policy.RED_LINE_PATTERNS、winshell）。
RED_LINES_EN: dict[str, str] = {
    "磁盘级操作": "a disk-level operation",
    "关机或重启": "shutting down or restarting the computer",
    "发布软件包": "publishing a package",
    "直接写块设备": "writing straight to a disk device",
    "删除注册表": "deleting from the registry",
    "编码过的命令（看不出要做什么）": "an encoded command that hides what it does",
    "下载内容并直接执行": "downloading something and running it",
    "关闭系统防护": "turning off system protection",
    "递归删除大范围目录": "deleting a wide folder and everything in it",
    "不加确认地删除整棵目录树": "deleting a whole folder tree without asking",
    "改系统目录或整盘的权限": "changing permissions on a system folder or a whole drive",
}

# 测试接口、登录那几句里的「原因」（providers._FAILURE_RULES 那套中文原因的英文在 providers._REASON_EN）。
_SENTENCES_EN: dict[str, str] = {
    # providers.check_model / check_base_url / update
    "模型名只能是字母、数字和 . - _ / : ~ [ ]，不超过 128 个字":
        "A model name can only contain letters, digits and . - _ / : ~ [ ], up to 128 characters.",
    "地址要以 https:// 开头，比如 https://example.com/anthropic":
        "The address must start with https://, for example https://example.com/anthropic",
    "只有本机地址（127.0.0.1）可以用 http://，别的要 https://":
        "Only an address on this computer (127.0.0.1) can use http://. Any other address needs https://",
    "地址里不要带用户名密码，Key 单独填":
        "Leave the user name and password out of the address, and enter the key separately.",
    "Claude 走本机登录，模型跟着任务服务的 TASK_MODEL":
        "Claude uses the account signed in on this Mac. Its model is the TASK_MODEL setting of the task service.",
    "只有「自定义」能改地址": "Only the Custom provider's address can be changed.",
    "只有「自定义」能改名字": "Only the Custom provider's name can be changed.",
    "只有「自定义」能改看不看图": "Only the Custom provider's image setting can be changed.",
    # providers.probe
    "这台 Mac 上找不到 claude 命令行": "Claude Code isn't installed on this Mac.",
    "Claude 还没登录：点「连接」": "Claude isn't signed in. Click Connect.",
    "通：本机登录": "Working: signed in on this Mac",
    "Claude 走本机登录，不用测": "Claude uses the account signed in on this Mac. There is nothing to test.",
    # local_cli
    "登录要用的本机端口被占着（可能另一个登录还开着）：关掉它再点一次「连接」":
        "The port that sign-in needs is in use, perhaps by another sign-in that is still open. Close it, then click Connect again.",
    "登录被取消了": "Sign-in was canceled.",
    "登录超时了，再点一次「连接」": "Sign-in timed out. Click Connect again.",
    "连不上登录服务器，检查一下网络": "Can't reach the sign-in server. Check the network connection.",
    "登录没成功": "Sign-in didn't succeed.",
    "浏览器里登录中…": "Signing in in the browser…",
    "已取消": "Canceled",
    "已连接": "Connected",
    "登录窗口结束了，但还是没登上：再点一次「连接」": "The sign-in window closed, but you aren't signed in. Click Connect again.",
    # policy.resolve_workdir
    "未配置任何允许的文件夹（ALLOWED_DIRS 和 Mac 上的「允许的文件夹」都是空的），出于安全考虑拒绝执行任何任务":
        "No folders are allowed on this Mac yet, so no task can run. Add one under Allowed Folders in the Mac console.",
    # agent_images（写给模型的工具结果，也出现在会话记录里）
    "这台机器上没有 sips，转不了图片": "This computer can't convert images.",
    "图片转换超时": "Converting the image took too long.",
    "图片转换失败（sips 认不出这张图）": "The image couldn't be converted: its format wasn't recognized.",
    "图片转换失败": "The image couldn't be converted.",
    "图片压缩之后还是太大": "The image is still too large after compressing.",
    "图片转换失败（读不出尺寸）": "The image couldn't be converted: its size couldn't be read.",
    "文件不存在": "The file doesn't exist.",
    "这个文件不在允许的目录里": "This file is outside the allowed folders.",
    "这是敏感文件，不发": "This is a sensitive file, so it won't be sent.",
    "文件读不了": "The file can't be read.",
    "这不是一个普通文件": "This isn't a regular file.",
    "文件是空的": "The file is empty.",
    "不是这一轮产生的文件": "This file wasn't made in this turn.",
    "这不是图片（PNG / JPEG / GIF / WebP / HEIC）": "This isn't an image (PNG, JPEG, GIF, WebP or HEIC).",
    "这张图这一轮已经发给用户了，不用再发": "This image was already sent to the user in this turn. Don't send it again.",
    "没给图片路径（path）": "No image path was given.",
    "图片尺寸不对": "The image dimensions are wrong.",
    "编号不合法": "The image id isn't valid.",
}

# task-server 自己拼的句子里带值的那些。``{x}`` 这类值原样带过去（文件名、模型名、接口名）；
# 名字叫 ``name`` 的再过一遍 :func:`localize_name`，``reason`` / ``what`` 过一遍下面的原因表。
_DETAIL_EN: tuple[tuple[_re.Pattern[str], str], ...] = (
    # images.py / store.py
    (_re.compile(r"^一次最多带 (?P<n>\d+) 张图$"), "You can attach at most {n} images at a time."),
    (_re.compile(r"^(?P<what>图片|缩略图)是空的$"), "{what} is empty."),
    (_re.compile(r"^(?P<what>图片|缩略图)太大了$"), "{what} is too large."),
    (_re.compile(r"^(?P<what>图片|缩略图)不是合法的 base64$"), "{what} couldn't be read. Try sending it again."),
    (_re.compile(r"^(?P<what>图片|缩略图)不是 JPEG 格式$"), "{what} isn't a JPEG."),
    # models.check_choice
    (_re.compile(r"^(?P<name>.+) 不支持调强度$"), "{name} has no effort setting."),
    (_re.compile(r"^不认识的强度：(?P<x>.+)$"), "{x} isn't an effort level Ahoy knows."),
    (_re.compile(r"^(?P<name>.+) 没有「(?P<effort>.+)」这一档$"), "{name} has no {effort} effort level."),
    # providers
    (_re.compile(r"^(?P<name>.+) 还没填好，不能设成默认$"), "{name} isn't set up yet, so it can't be the default."),
    (_re.compile(r"^(?P<name>.+) 还没填好 Key，"), "{name} has no key yet. Enter one under AI Providers in the Mac console."),
    (_re.compile(r"^通：本机登录（(?P<name>.+)）$"), "Working: signed in on this Mac ({name})"),
    (_re.compile(r"^通（(?P<ms>\d+) 毫秒，模型 (?P<x>.+)）$"), "Working ({ms} ms, model {x})"),
    (_re.compile(r"^通（(?P<name>[^，]+)，(?P<ms>\d+) 毫秒，模型 (?P<model>.+)）$"), "Working ({name}, {ms} ms, model {model})"),
    (_re.compile(r"^不通：(?P<n>\d+) 秒没回应$"), "Not working: no reply within {n} seconds."),
    (_re.compile(r"^不通：连不上 (?P<x>.+)$"), "Not working: can't reach {x}."),
    (_re.compile(r"^不通：这个账号用不了模型 (?P<x>[^，]+)，可以改成 (?P<y>.+)$"),
     "Not working: this account can't use the model {x}. Try {y} instead."),
    (_re.compile(r"^不通：这个账号用不了模型 (?P<x>.+)$"), "Not working: this account can't use the model {x}."),
    (_re.compile(r"^不通：它不认模型名 (?P<x>.+)$"), "Not working: it doesn't recognize the model name {x}."),
    (_re.compile(r"^不通：(?P<reason>.+)$", _re.S), "Not working: {reason}"),
    # local_cli
    (_re.compile(r"^这台 Mac 上找不到 (?P<x>\S+) 命令行，先装上再连接$"),
     "{x} isn't installed on this Mac. Install it, then connect."),
    (_re.compile(r"^(?P<x>\S+) 的登录命令起不来$"), "The sign-in command of {x} couldn't be started."),
    (_re.compile(r"^等了 (?P<n>\d+) 分钟还没登完，已经停了：再点一次「连接」$"),
     "Sign-in wasn't finished after {n} minutes, so it was stopped. Click Connect again."),
    (_re.compile(r"^已连接：(?P<name>.+)$"), "Connected: {name}"),
    (_re.compile(r"^登录没成功：(?P<x>.+)$", _re.S), "Sign-in didn't succeed. The sign-in command said: {x}"),
    (_re.compile(r"^(?P<key>[A-Z_]+|配置) 指的 (?P<x>.+) 是批处理文件，不能直接执行，也找不到它背后的程序："),
     "{key} points to {x}, a batch file that Ahoy doesn't run, and the program behind it wasn't found. "
     "Point it to the .exe file, or remove the line so that Ahoy looks for the program itself."),
    (_re.compile(r"^(?P<key>[A-Za-z_]+) 指的 (?P<x>.+) 不存在："),
     "{key} points to {x}, which doesn't exist. Correct it in .env, or remove the line so that Ahoy looks for the program itself."),
    (_re.compile(r"^不执行批处理文件：(?P<x>.+)$"), "Ahoy doesn't run batch files: {x}"),
    # policy.resolve_workdir（PolicyViolation）
    (_re.compile(r"^工作目录不存在或无法解析：(?P<x>.+)$"), "The folder {x} doesn't exist or can't be opened."),
    (_re.compile(r"^工作目录不是一个目录：(?P<x>.+)$"), "{x} isn't a folder."),
    (_re.compile(r"^(?P<x>.+) 不在允许的工作目录白名单内$"), "{x} isn't in the allowed folders."),
    (_re.compile(r"^(?P<x>.+) 是 Ahoy 自己的安装文件夹，不能在里面工作$"),
     "{x} is the folder Ahoy is installed in. The agent can't work there."),
    (_re.compile(r"^(?P<x>.+) 不在允许的目录白名单内$"), "{x} is outside the allowed folders."),
    (_re.compile(r"^这是不允许自动执行的操作（(?P<what>.+)）$"), "This kind of action is never run from Ahoy ({what})."),
    # agent_images
    (_re.compile(r"^图片太大了（超过 (?P<n>\d+) MB）$"), "The image is too large (over {n} MB)."),
    (_re.compile(r"^这一轮已经发了 (?P<n>\d+) 张图，不能再发了$"), "{n} images were already sent in this turn. No more can be sent."),
    (_re.compile(r"^已发给用户（(?P<x>.+)）$"), "Sent to the user ({x})."),
    (_re.compile(r"^发不了：(?P<reason>.+)$", _re.S), "The image can't be sent. {reason}"),
    # executor：晚到的答复、对不上的状态（409 的 detail）
    (_re.compile(r"^任务 (?P<x>\S+) 现在没在做（.+）$"), "That task isn't running any more."),
    (_re.compile(r"^任务 (?P<x>\S+) 现在没有在等决定$"), "That task isn't waiting for an answer any more."),
    (_re.compile(r"^权限请求 (?P<x>\S+) 已经不在等了$"), "That request was already answered."),
    (_re.compile(r"^任务 (?P<x>\S+) 当前不在等待确认（.+）$"), "That task isn't waiting for approval any more."),
    (_re.compile(r"^不认识的决定：(?P<x>.+)$"), "{x} isn't an answer Ahoy knows."),
    (_re.compile(r"^没有这个选项：(?P<x>.+)$", _re.S), "That isn't one of the options: {x}"),
    (_re.compile(r"^(?P<x>\S+) 不在等选择$"), "That task isn't waiting for a choice any more."),
    (_re.compile(r"^只有 (?P<n>\d+) 个选项$"), "There are only {n} options."),
    (_re.compile(r"^会话不存在：(?P<x>.+)$"), "That session no longer exists."),
)

_CJK = _re.compile(r"[㐀-鿿]")


def _reason_en(reason: str) -> str:
    """「不通：…」「发不了：…」冒号后面那半句。"""
    from . import providers  # 晚导入：providers 要用这个模块

    if reason in _SENTENCES_EN:
        return _SENTENCES_EN[reason]
    known = providers.failure_reason_en(reason)
    if known != reason:
        return known[:1].upper() + known[1:] + "."
    return localize_detail(reason, LANG_EN)


def localize_detail(message: str, lang: object = DEFAULT_LANG) -> str:
    """一句已经拼好的中文 → 英文。中文请求、认不出来的原样给。"""
    if not is_en(lang) or not isinstance(message, str) or not _CJK.search(message):
        return message
    text = message.strip()
    if text in _SENTENCES_EN:
        return for_this_computer(_SENTENCES_EN[text], lang)
    for pattern, english in _DETAIL_EN:
        match = pattern.match(text)
        if not match:
            continue
        fields: dict[str, str] = {}
        for key, value in match.groupdict().items():
            if key == "what":
                value = _WHAT_EN.get(value) or ", ".join(
                    RED_LINES_EN.get(part, part) for part in value.split("、")
                )
            elif key in ("name", "model"):
                value = localize_name(value, lang)
            elif key == "effort":
                value = localize_effort_label(value, lang)
            elif key == "reason":
                value = _reason_en(value)
            fields[key] = value
        return for_this_computer(english, lang).format(**fields)
    from . import providers  # 晚导入

    return providers.localize_provider_error(message, lang)
