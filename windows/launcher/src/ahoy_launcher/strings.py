# SPDX-License-Identifier: AGPL-3.0-only
"""Every text of the Ahoy window and the tray icon, in English and Simplified Chinese.

One table for the page (it receives the table of its language when it loads) and for the tray
menu. The language follows the Windows display language; anything else than Simplified Chinese gets
English. ``AHOY_LANG=en|zh`` overrides it (tests, screenshots).

``{name}`` marks a value that is filled in where the text is used.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

LANGUAGES = ("en", "zh")
ENV_LANG = "AHOY_LANG"

EN: dict[str, str] = {
    # status row
    "status_running": "Running",
    "status_starting": "Starting…",
    "status_restarting": "Restarting…",
    "status_stopping": "Stopping…",
    "status_stopped": "Stopped",
    "status_failed": "Could not start",
    "sub_running": "Your iPhone can reach this computer.",
    "sub_starting": "The first start can take a minute.",
    "sub_restarting": "Back in a moment.",
    "sub_restarting_folders": "Restarting so that the new folder list takes effect.",
    "sub_stopping": "Closing connections.",
    "sub_stopped": "The iPhone cannot connect until you start Ahoy.",
    "sub_failed": "See below for what went wrong.",
    "btn_stop": "Stop",
    "btn_start": "Start",
    "btn_retry": "Retry",
    "btn_more": "More",
    # failure card
    "service_task-server": "task service",
    "service_ws-gateway": "gateway",
    "fail_exited": "The {service} stopped while starting (exit code {code}).",
    "fail_died": "The {service} stopped unexpectedly (exit code {code}).",
    "fail_timeout": "The {service} did not answer within {seconds} seconds.",
    "fail_port": "Port {port}, which the {service} needs, is already used by another program. "
                 "Close that program, then press Retry.",
    "fail_port_hint": "It looks as if port {port} is used by another program. Close that program "
                      "(or another copy of Ahoy), then press Retry.",
    "fail_port_find": "To see which program it is, run in PowerShell:",
    "fail_error": "Ahoy hit an unexpected problem while starting.",
    "fail_log": "Last lines of {file}",
    "btn_open_logs": "Open Log Folder",
    # getting started
    "gs_title": "Getting Started",
    "gs_folder": "Choose a project folder",
    "gs_folder_btn": "Choose Folder",
    "gs_agent": "Install and sign in to Claude Code or Codex",
    "gs_agent_done": "{agent} signed in",
    "gs_agent_btn": "How",
    "gs_pair": "Pair your iPhone",
    "gs_pair_done": "iPhone paired",
    "gs_pair_btn": "Show Code",
    "gs_done": "All set. Open Ahoy on the iPhone and give it a task.",
    "gs_hide": "Hide",
    # allowed folders
    "folders_title": "Allowed Folders",
    "folders_hint": "The agent can read and change files only inside these folders.",
    "folders_empty": "No folder yet. The agent cannot work anywhere until you add one.",
    "folders_picking": "Choose a folder in the dialog that just opened. It may be behind this window.",
    "btn_add": "Add",
    "btn_remove": "Remove",
    "btn_cancel": "Cancel",
    "btn_ok": "OK",
    "remove_confirm": "Remove this folder from the list? The agent can no longer work in it. "
                      "Nothing on your disk is deleted.",
    "folder_problem": "This folder can no longer be used:",
    "refused_title": "Not added",
    "reason_path_missing": "This folder does not exist, or its name is written in a form Ahoy does not accept.",
    "reason_path_not_dir": "This is a file, not a folder.",
    "reason_path_no_access": "Windows does not let your account open this folder.",
    "reason_path_is_root": "This is a whole drive. The agent could then change every file on it. "
                      "Choose the folder of one project instead.",
    "reason_path_is_home_or_above": "This is your whole user folder, or a folder above it. It holds your documents, "
                      "passwords and settings. Choose the folder of one project instead.",
    "reason_path_is_system": "This is a system folder (Windows, Program Files, another user's files or similar). "
                        "The agent must not work there.",
    "reason_path_is_sensitive": "This folder holds keys, passwords or program settings (for example AppData or "
                           ".ssh). The agent must not work there.",
    "reason_path_is_ahoy": "This is the folder Ahoy itself is installed in. The agent must not work there.",
    "reason_not_storable": "The name of this folder contains characters that Ahoy's settings file cannot "
                           "hold safely (a semicolon, ' #', quotes at the ends or ${...}). Rename the "
                           "folder or choose another one.",
    "reason_unknown": "Ahoy does not accept this folder.",
    "wide_title": "This is a wide folder",
    "wide_body": "The agent could read and change everything in it, not just one project. "
                 "The folder of a single project is safer.",
    "wide_confirm": "Allow the Whole Folder",
    "wide_cancel": "Don't Add",
    "notice_exists": "Already in the list",
    "notice_expired": "That took too long, so nothing was added. Press Add to choose the folder again.",
    "notice_no_dialog": "The folder dialog could not be opened on this computer. "
                        'Use "Ahoy (console)" in the Start Menu and press F to add a folder there.',
    # agent
    "agents_title": "Agent",
    "agent_connected": "signed in",
    "agent_logged_out": "installed, not signed in",
    "agent_installed": "installed (Ahoy could not tell whether it is signed in)",
    "agent_missing": "not installed",
    "agent_unknown": "could not check",
    "agent_checking": "Checking…",
    "agent_install": "To install, run in PowerShell:",
    "agent_login": "To sign in, run in PowerShell:",
    "agent_login_maybe": "If tasks fail, sign in. Run in PowerShell:",
    "agent_bad_path": "{key} in the settings file points to a file that does not exist or cannot be run.",
    "agent_unusable": "Found {path}, but Ahoy cannot use it: it is a batch file (.cmd) and the program "
                      "behind it was not found.",
    "agent_update": "To repair it, run in PowerShell, then press Check Again:",
    "agent_outdated": "This version is too old for the newest models: {model} needs {title} {needs} or later. "
                      "To update, run in PowerShell, then press Check Again:",
    "agents_none": "Neither is ready yet. Ahoy runs and the iPhone can connect, but tasks fail until "
                   "one of them is installed and signed in.",
    "btn_recheck": "Check Again",
    "btn_copy": "Copy",
    "copied": "Copied",
    # phone
    "phone_label": "iPhone:",
    "phone_connected": "connected",
    "phone_idle": "paired · not connected right now",
    "phone_idle_hint": "It connects when Ahoy is open on the iPhone.",
    "phone_never": "not paired yet",
    "phone_stopped": "cannot connect while Ahoy is stopped",
    # remote service (the words of the Mac console)
    "remote_label": "Remote service:",
    "remote_online": "online",
    "remote_online_hint": "The iPhone can also connect from other networks, such as mobile data. "
                          "If it was paired before this was available, scan the code once more.",
    "remote_starting": "coming online…",
    "remote_starting_hint": "Until then the iPhone connects on the same Wi-Fi only.",
    "remote_off": "not running",
    "remote_off_hint": "The iPhone connects on the same Wi-Fi only. See iroh-bridge.log in the log folder.",
    # pairing code
    "pair_title": "Pair Your iPhone",
    "pair_steps": "Open the Camera on the iPhone, point it at the code and tap the Ahoy link.",
    "pair_address": "This computer: {address}",
    "pair_secret": "This code contains the connection token. Anyone who scans it can send tasks to "
                   "this computer. Do not photograph or share it.",
    "pair_trouble": "iPhone cannot connect?",
    "pair_trouble_wifi": "The iPhone and this computer must be on the same Wi-Fi (or the same Tailscale network), unless the remote service is online.",
    "pair_trouble_firewall": 'If Windows Firewall asked about "Python", choose Allow for private networks. '
                             "If it never asked, run this in PowerShell as administrator:",
    "pair_trouble_public": "Windows treats the current network as Public, so the iPhone cannot reach this "
                           "computer. If this is your home or office Wi-Fi, set it to Private in "
                           "Settings › Network & internet.",
    "pair_error_stopped": "Start Ahoy first. The iPhone can only connect while Ahoy runs.",
    "pair_error_address": "Ahoy could not find this computer's address on a local network. Connect to the "
                          "same Wi-Fi as the iPhone and try again.",
    "pair_error_settings": "Ahoy could not make a pairing code from the current settings. "
                           "See launcher.log in the log folder.",
    "btn_done": "Done",
    # menu
    "menu_autostart": "Start at Sign-In",
    "menu_notify": "Notify me when a session needs approval",
    "menu_logs": "Open Log Folder",
    "menu_getting_started": "Show Getting Started",
    "menu_about": "About Ahoy",
    "menu_quit": "Quit Ahoy",
    "btn_close": "Close",
    "about_tagline": "Ahoy! Your agent is calling you.",
    "about_version": "Version",
    "about_build": "Build",
    "about_commit": "Commit",
    "about_dev": "development copy",
    "about_license": "Open source under the AGPL-3.0 license. This is an unsigned test build.",
    # tabs and sessions
    "tab_sessions": "Sessions",
    "tab_settings": "Settings",
    "tab_badge": "{count} waiting for your approval",
    "state_waiting": "Needs approval",
    "state_running": "Running",
    "state_unread": "New report",
    "state_failed": "Failed",
    "state_idle": "Idle",
    "session_untitled": "New session",
    "sessions_empty": "No sessions yet. Sessions are started from Ahoy on the iPhone.",
    "sessions_stopped": "Ahoy is stopped. Start it to see the sessions.",
    "sessions_starting": "The sessions appear here when Ahoy is running.",
    "sessions_unreachable": "Ahoy could not read the sessions from its task service. Trying again…",
    "sessions_loading": "Loading…",
    "time_now": "just now",
    "time_min": "{n} min ago",
    "time_hour": "{n} hr ago",
    "time_yesterday": "yesterday",
    "time_days": "{n} days ago",
    # one session
    "btn_back": "Back",
    "detail_readonly": "To give instructions, use Ahoy on the iPhone.",
    "detail_earlier": "Earlier parts of this conversation are not shown here.",
    "detail_empty": "Nothing has happened in this session yet.",
    "detail_gone": "This session is no longer in the list.",
    "detail_stopped": "Ahoy is not running, so the conversation cannot be read right now.",
    "line_you": "You",
    "line_allowed": "Allowed",
    "line_denied": "Denied",
    "line_turn": "Turn ended  {seconds}s",
    "line_image_tool": "Send image",
    "line_images_user": "Images attached: {n} (see them on the iPhone)",
    "line_images_agent": "Images from the agent: {n} (see them on the iPhone)",
    "line_changes": "Changes in this turn: {files} files, +{added} −{removed}",
    "line_more": "Show more",
    "line_less": "Show less",
    # stopping a session
    "btn_stop_session": "Stop Session",
    "stop_confirm": "Stop this session? The agent stops what it is doing and drops what is queued. "
                    "Files it has already changed stay as they are.",
    "stop_yes": "Stop Session",
    "stop_no": "Keep It Running",
    "stop_sending": "Stopping…",
    "stop_done_title": "Stopping",
    "stop_done_body": "The agent stops at its current step. The iPhone shows the session as stopped too.",
    "stop_stale_title": "Nothing to stop",
    "stop_stale_body": "This session had already finished, or it was stopped on the iPhone.",
    "stop_failed_title": "The session was not stopped",
    "stop_failed_body": "Ahoy could not pass the request to its task service. Try again, or stop the session "
                        "on the iPhone.",
    # a request that waits for an answer
    "req_title": "Authorization needed: {tool}",
    "req_title_plan": "The Agent Proposes a Plan",
    "req_title_choice": "The agent needs you to pick one",
    "req_folder": "In folder",
    "req_lines": "{n} lines. Scroll to read all of it.",
    "req_allow": "Allow",
    "req_deny": "Deny",
    "req_deny_note": "Allow lets this one action run. Deny stops the task.",
    "req_plan_note": "Allow lets the agent carry out this plan. Deny stops the task.",
    "req_choice_note": "Answer this one on the iPhone.",
    "req_too_long": "This request is too long to show in full here, so it cannot be allowed on this computer. "
                    "Read and answer it on the iPhone, or deny it here.",
    "req_sending": "Sending…",
    "req_stale_title": "Already answered",
    "req_stale_body": "That request is no longer waiting: it was answered on the iPhone, it timed out, or a newer "
                      "request replaced it. Nothing was approved from this computer.",
    "req_failed_title": "Your answer was not delivered",
    "req_failed_body": "Ahoy could not pass your answer to its task service, so nothing was approved. "
                       "Try again, or answer on the iPhone.",
    # window without a launcher behind it
    "lost_title": "Ahoy has quit",
    "lost_body": "You can close this window. To use Ahoy again, start it from the Start Menu.",
    "expired_title": "This Ahoy window has expired",
    "expired_body": "Close it, then open Ahoy again from the Start Menu or from its icon near the clock.",
    # tray icon and messages outside the window
    "tray_open": "Open Ahoy",
    "tray_quit": "Quit Ahoy",
    "tray_running": "Ahoy is running",
    "tray_starting": "Ahoy is starting…",
    "tray_stopped": "Ahoy is stopped",
    "tray_failed": "Ahoy could not start",
    "close_notice_title": "Ahoy is still running",
    "close_notice_body": "Your iPhone can still reach this computer. To open the window again or to quit, "
                         "click the Ahoy icon near the clock (it may be behind the ^ arrow).",
    "notify_title": "{title} needs your approval",
    "notify_title_choice": "{title} has a question for you",
    "notify_body": "Tool: {tool}. Click to open the session in Ahoy.",
    "notify_body_plan": "The agent proposes a plan. Click to read it in Ahoy.",
    "notify_body_choice": "Answer it in Ahoy on the iPhone.",
    "dialog_title": "Choose a project folder for Ahoy",
    "console_running": 'Ahoy is already running in a console window ("Ahoy (console)"). '
                       "Press Q in that window to stop it, then start Ahoy again.",
    "crash_body": "Ahoy hit a problem and had to close. Details are in launcher.log in this folder:",
}

ZH: dict[str, str] = {
    "status_running": "运行中",
    "status_starting": "正在启动…",
    "status_restarting": "正在重启…",
    "status_stopping": "正在停止…",
    "status_stopped": "已停止",
    "status_failed": "启动失败",
    "sub_running": "手机现在可以连到这台电脑。",
    "sub_starting": "第一次启动可能要一分钟。",
    "sub_restarting": "马上就好。",
    "sub_restarting_folders": "正在重启，让新的文件夹名单生效。",
    "sub_stopping": "正在断开连接。",
    "sub_stopped": "启动之后手机才能连上。",
    "sub_failed": "出了什么问题见下面。",
    "btn_stop": "停止",
    "btn_start": "启动",
    "btn_retry": "重试",
    "btn_more": "更多",
    "service_task-server": "任务服务",
    "service_ws-gateway": "网关",
    "fail_exited": "{service}在启动过程中退出了（退出码 {code}）。",
    "fail_died": "{service}意外退出了（退出码 {code}）。",
    "fail_timeout": "{service}等了 {seconds} 秒也没有响应。",
    "fail_port": "{service}要用的端口 {port} 已经被别的程序占用。请关掉那个程序，再点“重试”。",
    "fail_port_hint": "看起来端口 {port} 被别的程序占用了。请关掉那个程序（或者另一个 Ahoy），再点“重试”。",
    "fail_port_find": "想知道是哪个程序，可以在 PowerShell 里运行：",
    "fail_error": "Ahoy 启动时遇到了意外的问题。",
    "fail_log": "{file} 的最后几行",
    "btn_open_logs": "打开日志文件夹",
    "gs_title": "开始使用",
    "gs_folder": "选一个项目文件夹",
    "gs_folder_btn": "选择文件夹",
    "gs_agent": "安装并登录 Claude Code 或 Codex",
    "gs_agent_done": "{agent} 已登录",
    "gs_agent_btn": "怎么做",
    "gs_pair": "配对你的 iPhone",
    "gs_pair_done": "iPhone 已配对",
    "gs_pair_btn": "显示配对码",
    "gs_done": "都准备好了。在 iPhone 上打开 Ahoy，给它派个任务试试。",
    "gs_hide": "收起",
    "folders_title": "允许的文件夹",
    "folders_hint": "Agent 只能读取和修改这些文件夹里的文件。",
    "folders_empty": "还没有文件夹。添加之前，Agent 哪里都不能动。",
    "folders_picking": "请在刚弹出的对话框里选择文件夹。它可能被这个窗口挡住了。",
    "btn_add": "添加",
    "btn_remove": "移除",
    "btn_cancel": "取消",
    "btn_ok": "知道了",
    "remove_confirm": "把这个文件夹移出名单？之后 Agent 就不能在里面工作了。磁盘上的文件不会被删除。",
    "folder_problem": "这个文件夹现在不能用了：",
    "refused_title": "没有添加",
    "reason_path_missing": "这个文件夹不存在，或者它的写法 Ahoy 不接受。",
    "reason_path_not_dir": "这是一个文件，不是文件夹。",
    "reason_path_no_access": "Windows 不允许你的账户打开这个文件夹。",
    "reason_path_is_root": "这是一整个磁盘。加进来的话，Agent 能改动盘上的每一个文件。请改选某一个项目的文件夹。",
    "reason_path_is_home_or_above": "这是你的整个用户文件夹（或者它的上级），里面有你的文档、密码和各种设置。"
                      "请改选某一个项目的文件夹。",
    "reason_path_is_system": "这是系统文件夹（Windows、Program Files、其他用户的文件之类）。Agent 不能在这里工作。",
    "reason_path_is_sensitive": "这个文件夹里放着密钥、密码或程序设置（比如 AppData、.ssh）。Agent 不能在这里工作。",
    "reason_path_is_ahoy": "这是 Ahoy 自己的安装文件夹。Agent 不能在这里工作。",
    "reason_not_storable": "这个文件夹的名字里有 Ahoy 的设置文件存不了的字符（分号、“ #”、首尾的引号或 ${...}）。"
                           "请给文件夹改个名字，或者换一个文件夹。",
    "reason_unknown": "Ahoy 不接受这个文件夹。",
    "wide_title": "这个文件夹范围很大",
    "wide_body": "Agent 能读取和修改里面的所有东西，而不只是某一个项目。只选单个项目的文件夹更安全。",
    "wide_confirm": "仍然允许整个文件夹",
    "wide_cancel": "不添加",
    "notice_exists": "已经在名单里了",
    "notice_expired": "等得太久，这次没有添加。请点“添加”重新选择文件夹。",
    "notice_no_dialog": "这台电脑上打不开文件夹选择对话框。请从开始菜单打开“Ahoy (console)”，在那里按 F 添加文件夹。",
    "agents_title": "Agent",
    "agent_connected": "已登录",
    "agent_logged_out": "已安装，还没登录",
    "agent_installed": "已安装（Ahoy 看不出它有没有登录）",
    "agent_missing": "未安装",
    "agent_unknown": "检查失败",
    "agent_checking": "正在检查…",
    "agent_install": "安装方法：在 PowerShell 里运行",
    "agent_login": "登录方法：在 PowerShell 里运行",
    "agent_login_maybe": "如果任务执行失败，请先登录。在 PowerShell 里运行",
    "agent_bad_path": "设置文件里的 {key} 指向了一个不存在或无法运行的文件。",
    "agent_unusable": "找到了 {path}，但 Ahoy 用不了它：这是一个批处理文件（.cmd），找不到它背后真正的程序。",
    "agent_update": "修复方法：在 PowerShell 里运行下面的命令，然后点「重新检查」",
    "agent_outdated": "这个版本太旧，用不了最新的模型：{model} 需要 {title} {needs} 或更高版本。"
                      "升级方法：在 PowerShell 里运行下面的命令，然后点「重新检查」",
    "agents_none": "两个都还没准备好。Ahoy 照常运行，手机也能连上，但要等其中一个装好并登录之后才能执行任务。",
    "btn_recheck": "重新检查",
    "btn_copy": "复制",
    "copied": "已复制",
    "phone_label": "手机：",
    "phone_connected": "iPhone · 已连接",
    "phone_idle": "已配对 · 现在没有连着",
    "phone_idle_hint": "在 iPhone 上打开 Ahoy 就会连上。",
    "phone_never": "还没有配对",
    "phone_stopped": "Ahoy 停止时手机连不上",
    "remote_label": "远程服务：",
    "remote_online": "已上线",
    "remote_online_hint": "手机不在同一个 Wi-Fi 时（比如用移动网络）也能连上。如果是在有这个功能之前配对的，请重新扫一次码。",
    "remote_starting": "正在上线…",
    "remote_starting_hint": "上线之前，手机只能在同一个 Wi-Fi 下连接。",
    "remote_off": "没在跑",
    "remote_off_hint": "手机只能在同一个 Wi-Fi 下连接。原因见日志文件夹里的 iroh-bridge.log。",
    "pair_title": "配对 iPhone",
    "pair_steps": "打开 iPhone 的相机对准这个码，再点一下出现的 Ahoy 链接。",
    "pair_address": "这台电脑：{address}",
    "pair_secret": "这个码里带着连接密钥，扫到它的人就能给这台电脑派任务。不要拍照，也不要发给别人。",
    "pair_trouble": "手机连不上？",
    "pair_trouble_wifi": "手机和这台电脑要连着同一个 Wi-Fi（或者在同一个 Tailscale 网络里），除非远程服务已经上线。",
    "pair_trouble_firewall": "Windows 防火墙如果问过是否允许“Python”，请对专用网络选“允许”。"
                             "如果从来没问过，请用管理员身份打开 PowerShell，运行：",
    "pair_trouble_public": "Windows 把当前的网络当成了“公用网络”，所以手机连不进来。如果这是家里或办公室的 Wi-Fi，"
                           "请到“设置 › 网络和 Internet”里把它改成“专用网络”。",
    "pair_error_stopped": "请先启动 Ahoy。只有它在运行时手机才能连上。",
    "pair_error_address": "Ahoy 没找到这台电脑在局域网里的地址。请连上和手机相同的 Wi-Fi，再试一次。",
    "pair_error_settings": "按现在的设置生成不了配对码。详情见日志文件夹里的 launcher.log。",
    "btn_done": "完成",
    "menu_autostart": "登录 Windows 时自动启动",
    "menu_notify": "有会话等我批准时通知我",
    "menu_logs": "打开日志文件夹",
    "menu_getting_started": "显示“开始使用”",
    "menu_about": "关于 Ahoy",
    "menu_quit": "退出 Ahoy",
    "btn_close": "关闭",
    "about_tagline": "Ahoy! Your agent is calling you.",
    "about_version": "版本",
    "about_build": "构建号",
    "about_commit": "提交",
    "about_dev": "开发版",
    "about_license": "开源软件，采用 AGPL-3.0 许可证。这是未签名的测试版。",
    "tab_sessions": "会话",
    "tab_settings": "设置",
    "tab_badge": "{count} 个会话等你批准",
    "state_waiting": "等你批准",
    "state_running": "在跑",
    "state_unread": "有新汇报",
    "state_failed": "出错了",
    "state_idle": "空闲",
    "session_untitled": "新会话",
    "sessions_empty": "还没有会话。会话要在 iPhone 的 Ahoy 上发起。",
    "sessions_stopped": "Ahoy 已停止。启动之后才能看到会话。",
    "sessions_starting": "Ahoy 运行起来之后，会话会显示在这里。",
    "sessions_unreachable": "暂时读不到任务服务里的会话，正在重试…",
    "sessions_loading": "正在读取…",
    "time_now": "刚刚",
    "time_min": "{n} 分钟前",
    "time_hour": "{n} 小时前",
    "time_yesterday": "昨天",
    "time_days": "{n} 天前",
    "btn_back": "返回",
    "detail_readonly": "要给它下指令，请用 iPhone 上的 Ahoy。",
    "detail_earlier": "更早的对话没有显示在这里。",
    "detail_empty": "这个会话里还没有内容。",
    "detail_gone": "这个会话已经不在列表里了。",
    "detail_stopped": "Ahoy 没有在运行，现在读不到对话内容。",
    "line_you": "你",
    "line_allowed": "已放行",
    "line_denied": "已拒绝",
    "line_turn": "回合结束  {seconds}s",
    "line_image_tool": "发图",
    "line_images_user": "附了 {n} 张图（请在 iPhone 上看）",
    "line_images_agent": "Agent 发来 {n} 张图（请在 iPhone 上看）",
    "line_changes": "本次改动：{files} 个文件，+{added} −{removed}",
    "line_more": "展开",
    "line_less": "收起",
    "btn_stop_session": "停止会话",
    "stop_confirm": "停止这个会话？Agent 会停下手上的事，排着队的任务也一并取消。它已经改过的文件保持原样。",
    "stop_yes": "停止会话",
    "stop_no": "让它继续",
    "stop_sending": "正在停止…",
    "stop_done_title": "正在停止",
    "stop_done_body": "Agent 会停在当前这一步。手机上也会看到这个会话停了。",
    "stop_stale_title": "没有可停的",
    "stop_stale_body": "这个会话已经结束了，或者已经在手机上停了。",
    "stop_failed_title": "没有停下来",
    "stop_failed_body": "Ahoy 没能把请求交给任务服务。请再试一次，或者在 iPhone 上停止这个会话。",
    "req_title": "需要授权：{tool}",
    "req_title_plan": "Agent 给出了一份计划",
    "req_title_choice": "需要你选一个",
    "req_folder": "所在文件夹",
    "req_lines": "共 {n} 行，请滚动看完。",
    "req_allow": "允许",
    "req_deny": "拒绝",
    "req_deny_note": "「允许」只放行这一次操作；「拒绝」会终止这个任务。",
    "req_plan_note": "「允许」让 Agent 按这份计划去做；「拒绝」会终止这个任务。",
    "req_choice_note": "这一条请在 iPhone 上回答。",
    "req_too_long": "这条请求太长，这里没法完整显示，所以不能在这台电脑上允许。请到 iPhone 上查看并答复，"
                    "或者在这里直接拒绝。",
    "req_sending": "正在发送…",
    "req_stale_title": "这条已经答复过了",
    "req_stale_body": "那条请求已经不在等待了：可能在手机上答复过、超时了，或者被新的请求取代了。"
                      "这台电脑上没有批准任何操作。",
    "req_failed_title": "你的答复没有送到",
    "req_failed_body": "Ahoy 没能把你的答复交给任务服务，所以没有批准任何操作。请再试一次，或者在 iPhone 上答复。",
    "lost_title": "Ahoy 已经退出",
    "lost_body": "可以关掉这个窗口了。想再用的话，从开始菜单重新打开 Ahoy。",
    "expired_title": "这个 Ahoy 窗口已经失效",
    "expired_body": "请关掉它，再从开始菜单或者时钟旁边的 Ahoy 图标重新打开。",
    "tray_open": "打开 Ahoy",
    "tray_quit": "退出 Ahoy",
    "tray_running": "Ahoy 正在运行",
    "tray_starting": "Ahoy 正在启动…",
    "tray_stopped": "Ahoy 已停止",
    "tray_failed": "Ahoy 启动失败",
    "close_notice_title": "Ahoy 还在后台运行",
    "close_notice_body": "手机仍然可以连到这台电脑。想重新打开窗口或者退出，请点时钟旁边的 Ahoy 图标（它可能收在 ^ 箭头里）。",
    "notify_title": "{title} 等你批准",
    "notify_title_choice": "{title} 有个问题要你选",
    "notify_body": "工具：{tool}。点这里在 Ahoy 里打开这个会话。",
    "notify_body_plan": "Agent 给出了一份计划。点这里在 Ahoy 里查看。",
    "notify_body_choice": "请在 iPhone 的 Ahoy 上回答。",
    "dialog_title": "为 Ahoy 选择一个项目文件夹",
    "console_running": "Ahoy 已经在一个命令行窗口里运行了（“Ahoy (console)”）。请在那个窗口里按 Q 停掉它，再重新打开 Ahoy。",
    "crash_body": "Ahoy 遇到问题，只能关闭。详情在这个文件夹里的 launcher.log：",
}

TABLES: dict[str, dict[str, str]] = {"en": EN, "zh": ZH}

# Windows language identifiers of Simplified Chinese: zh-CN (0x0804) and zh-SG (0x1004).
_SIMPLIFIED_LANGIDS = frozenset({0x0804, 0x1004})


def table(lang: str) -> dict[str, str]:
    return TABLES.get(lang, EN)


def text(lang: str, key: str, **values: object) -> str:
    template = table(lang).get(key) or EN.get(key) or key
    for name, value in values.items():
        template = template.replace("{" + name + "}", str(value))
    return template


def _from_locale_name(name: str) -> str | None:
    lowered = name.strip().lower().replace("_", "-")
    if not lowered:
        return None
    if lowered.startswith("zh"):
        traditional = any(mark in lowered for mark in ("hant", "-tw", "-hk", "-mo"))
        return "en" if traditional else "zh"
    return "en"


def _windows_ui_langid() -> int | None:
    if os.name != "nt":
        return None
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetUserDefaultUILanguage())  # type: ignore[attr-defined]
    except Exception:
        return None


def detect_language(environ: Mapping[str, str] | None = None, langid: int | None = None) -> str:
    """``zh`` when the Windows display language is Simplified Chinese, otherwise ``en``."""
    env = os.environ if environ is None else environ
    forced = (env.get(ENV_LANG) or "").strip().lower()
    if forced in LANGUAGES:
        return forced
    if langid is None:
        langid = _windows_ui_langid()
    if langid is not None:
        return "zh" if langid in _SIMPLIFIED_LANGIDS else "en"
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        found = _from_locale_name(env.get(name) or "")
        if found:
            return found
    return "en"
