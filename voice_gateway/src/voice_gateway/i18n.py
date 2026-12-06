# SPDX-License-Identifier: AGPL-3.0-only
"""网关自己说的话：中文 + 英文（2026-11-28，见 docs/2026-11-28-英文支持.md）。

**只收「到得了用户那里」的字**：念出来的（问候、确认、按键提示、汇报结束语……）、
App 横幅上显示的（``error`` / ``session_op`` / ``image_ack`` 的 ``message``）。日志、
注释、只进日志的异常文本照旧中文，不进来。

语言是**每条连接**的：App 在 ``hello.lang`` 里报，之后可以发 ``set_language`` 改；
不报就是中文，和老 App 逐字节一样。网关再把它经请求头 ``X-Speech-Lang`` 带给
task-server（只有英文才带）。SIP 电话那条老路没有地方报语言，永远中文。

``t(key, lang, **fmt)``：英文缺了退回中文，键不存在直接 KeyError。
``localize(text, lang)``：一句中文固定句 → 同一条目的英文（模块里那些中文常量照旧
留着给老测试和老调用方，用到的那一刻按连接的语言换）。
"""

from __future__ import annotations

LANG_ZH = "zh"
LANG_EN = "en"
LANGS = (LANG_ZH, LANG_EN)
DEFAULT_LANG = LANG_ZH

# 网关 → task-server 的请求头（和 task_server.i18n.LANG_HEADER 同名）。
LANG_HEADER = "X-Speech-Lang"


def normalize_lang(raw: object) -> str:
    """``en`` / ``en-US`` / ``EN_gb`` → ``en``；别的（None、乱填）一律 ``zh``。"""
    if isinstance(raw, str):
        value = raw.strip().lower().replace("_", "-")
        if value == LANG_EN or value.startswith(LANG_EN + "-"):
            return LANG_EN
    return LANG_ZH


def is_en(lang: object) -> bool:
    return normalize_lang(lang) == LANG_EN


MESSAGES: dict[str, dict[str, str]] = {
    # ── 问候 ─────────────────────────────────────────
    "greeting": {"zh": "你好，我在。有什么要我做的？", "en": "Hi, I'm here. What can I do for you?"},
    "call_greeting": {"zh": "在呢，你说。", "en": "I'm here, go ahead."},
    # ── dialog.py：按键提示、确认句、汇报结束语 ─────────────
    "hotkey_help": {
        "zh": "按 1 批准，2 否决，3 听进度，4 切换 plan 模式，5 开关自动批准，0 重听，星号挂断。",
        "en": "Press 1 to approve, 2 to deny, 3 for progress, 4 to toggle plan mode, "
        "5 to toggle auto-approve, 0 to repeat, star to hang up.",
    },
    "app_decision_help": {
        "zh": "按 1 批准，按 2 拒绝，按 5 以后都自动批准。",
        "en": "Press 1 to approve, 2 to deny, or 5 to auto-approve from now on.",
    },
    "waiting_ignores_voice": {
        "zh": "有个任务在等你批准，说话不算数：按 1 批准，按 2 拒绝；想换件事就按住打断再说。",
        "en": "A task is waiting for your approval, so speech doesn't count: press 1 to approve or 2 to deny. "
        "To do something else, hold to interrupt, then speak.",
    },
    "confirm_allow": {"zh": "好，批准了，继续干活。", "en": "OK, approved. Carrying on."},
    "confirm_deny": {"zh": "好，不做了，等你的新指令。", "en": "OK, dropped. Waiting for your next instruction."},
    "confirm_auto": {"zh": "好，自动批准已打开，继续干活。", "en": "OK, auto-approve is on. Carrying on."},
    "auto_off_confirm": {"zh": "好，自动批准已关闭。", "en": "OK, auto-approve is off."},
    "confirm_choice": {"zh": "好，选好了，继续干活。", "en": "OK, option chosen. Carrying on."},
    "confirm_generic": {"zh": "好，这个请求已经处理了。", "en": "OK, that request has been handled."},
    "report_done": {"zh": "汇报完毕。", "en": "End of report."},
    "choice_incomplete": {
        "zh": "{prompt} 有其他任务排在前面，这个选项暂时报不全，稍后再打给我。",
        "en": "{prompt} Another task is ahead of this one, so I can't read out all the options right now. Call me again in a bit.",
    },
    "choice_key": {"zh": "按 {i} 选{option}", "en": "press {i} for {option}"},
    "choice_keys": {"zh": "{prompt} {keys}，按 0 重听。", "en": "{prompt} {keys}, or 0 to repeat."},
    "plan_announce": {
        "zh": "计划好了。{prompt} 按 1 批准执行，按 7 听完整计划，按 2 否决。",
        "en": "The plan is ready. {prompt} Press 1 to approve and run it, 7 to hear the full plan, or 2 to reject it.",
    },
    "waiting_notice": {"zh": "{lead} {count} 个任务在等你{noun}。", "en": "{count} task(s) waiting for your {noun}. "},
    "noun_confirm": {"zh": "确认", "en": "OK"},
    "noun_decide": {"zh": "决定", "en": "decision"},
    "help_choice": {"zh": "{picks}，0 重听，星号挂断。", "en": "{picks}, 0 to repeat, star to hang up."},
    "help_plan": {
        "zh": "按 1 批准执行，2 否决，7 听完整计划，0 重听，星号挂断。",
        "en": "Press 1 to approve and run, 2 to reject, 7 to hear the full plan, 0 to repeat, star to hang up.",
    },
    "key_unbound": {"zh": "这个键还没绑定。{help}", "en": "That key isn't assigned. {help}"},
    "deciding": {"zh": "正在处理，稍等一下。", "en": "Working on it, one moment."},
    "no_pending": {"zh": "现在没有需要确认的任务。", "en": "Nothing is waiting for your OK right now."},
    "task_server_down": {"zh": "抱歉，后台服务连不上，稍后再试。", "en": "Sorry, I can't reach the task server. Try again later."},
    "hangup": {"zh": "好的，有需要再打给我。", "en": "OK, call me if you need anything."},
    "no_plan": {"zh": "现在没有计划要听。", "en": "There's no plan to read right now."},
    "plan_empty": {"zh": "计划内容是空的。", "en": "The plan is empty."},
    "repeat_confirm": {"zh": "等你确认的是：{prompt} {help}", "en": "Waiting for your OK on: {prompt} {help}"},
    "nothing_said": {"zh": "刚才没说什么。", "en": "I haven't said anything yet."},
    "choice_needs_keys_incomplete": {
        "zh": "这个问题要按数字键选，但选项现在报不全，稍后再打给我。",
        "en": "This question needs a number key, but I can't read out all the options right now. Call me again in a bit.",
    },
    "choice_needs_keys": {"zh": "这个问题要按数字键选。{help}", "en": "This question needs a number key. {help}"},
    "remaining": {"zh": "{reply} 还有 {count} 个等你处理。{help}", "en": "{reply} {count} more waiting for you. {help}"},
    "no_choice": {"zh": "现在没有可选的问题。", "en": "There's no question to answer right now."},
    "choice_range": {"zh": "只有 {count} 个选项，按 1 到 {count}。", "en": "There are only {count} options; press 1 to {count}."},
    # 下面几条只有英文规则会用到（中文那套没有对应的意图），中文给个能念的兜底。
    "unclear_decision": {
        "zh": "没听清是批准还是拒绝。按 1 批准，按 2 拒绝。",
        "en": "Sorry, I didn't get a clear yes or no. Say yes or no, or press 1 to approve, 2 to deny.",
    },
    "unclear_choice": {
        "zh": "没听清选哪一个。{help}",
        "en": "Sorry, I didn't catch which option. Say just one option number. {help}",
    },
    "auto_already_on": {"zh": "自动批准本来就开着。", "en": "Auto-approve is already on."},
    "auto_already_off": {"zh": "自动批准本来就关着。", "en": "Auto-approve is already off."},
    "plan_already": {"zh": "plan 模式已经是这样了。", "en": "Plan mode is already set that way."},
    "mode_unknown": {
        "zh": "现在查不到开关的状态，按 5 切换自动批准、按 4 切换 plan 模式。",
        "en": "I can't check that switch right now. Press 5 to toggle auto-approve, or 4 to toggle plan mode.",
    },
    # ── recall.py：按 3 / 按 0 ──────────────────────────
    "nothing_to_repeat": {"zh": "还没有可以重听的内容。", "en": "There's nothing to repeat yet."},
    "repeat_allowed": {"zh": "那条请求已经批准了。", "en": "That request was already approved."},
    "repeat_denied": {"zh": "那条请求已经拒绝了。", "en": "That request was already denied."},
    "repeat_chosen": {"zh": "那个问题已经选好了。", "en": "That question was already answered."},
    "repeat_auto": {"zh": "那条请求已经自动批准了。", "en": "That request was already auto-approved."},
    "repeat_cancelled": {"zh": "那件事已经取消了。", "en": "That task was already cancelled."},
    "repeat_handled": {"zh": "那条请求已经处理了。", "en": "That request was already handled."},
    "help_plan_short": {"zh": "按 1 批准执行，按 2 否决。", "en": "Press 1 to approve and run it, or 2 to reject it."},
    "help_choice_short": {"zh": "按 0 重听选项。", "en": "Press 0 to hear the options again."},
    # ── session.py ─────────────────────────────────────
    "uplink_silent": {
        "zh": "手机送来的全是静音：系统电话刚切换，麦克风在恢复，稍等两秒再说；一直这样就挂断重拨。",
        "en": "The phone is only sending silence: the system call just switched and the mic is recovering. "
        "Wait two seconds and speak again; if it keeps happening, hang up and call again.",
    },
    "echo_dropped": {
        "zh": "刚才录到的像是 agent 自己念的话（回声），没当指令。是你说的就再说一遍。",
        "en": "That sounded like the agent's own voice (echo), so I ignored it. If it was you, please say it again.",
    },
    "lazy_key_failed": {"zh": "抱歉，这个按键没处理成功。", "en": "Sorry, that key didn't go through."},
    "internal_error": {"zh": "抱歉，我这边出了点问题。", "en": "Sorry, something went wrong on my end."},
    "no_mic_audio": {
        "zh": "通话里没收到手机的声音（麦克风一帧都没送上来）。挂断重拨试试。",
        "en": "No audio is reaching me from the phone (the mic hasn't sent a single frame). Try hanging up and calling again.",
    },
    "no_ptt_audio": {
        "zh": "这一句没收到手机的声音（麦克风一帧都没送上来），没去识别。再按一次试试，不行就重开 App。",
        "en": "No audio arrived from the phone for that one (the mic sent nothing), so I didn't transcribe it. "
        "Try again, and if that fails, restart the app.",
    },
    # ── ws_server.py：横幅、会话操作、图片 ──────────────────
    "report_unspoken": {
        "zh": "有一条汇报没念出来：{what}。文字在 App 的会话记录里能看到。",
        "en": "A report couldn't be read aloud: {what}. You can read it in the session in the app.",
    },
    "a_task": {"zh": "一个任务", "en": "a task"},
    "remaining_short": {"zh": "还有 {count} 个等你处理。", "en": "{count} more waiting for you."},
    "session_list_failed": {"zh": "取会话列表失败：{error}", "en": "Couldn't load the session list: {error}"},
    # 协议版本（2026-12-06）：App 太旧，Mac 上的 Ahoy 不再支持。握手被拒时那帧 error 的 message。
    "client_too_old": {
        "zh": "这个 App 版本太旧，Mac 上的 Ahoy 已经不支持了。请更新 iPhone 上的 Ahoy。",
        "en": "This version of the app is too old for Ahoy on your Mac. Please update Ahoy on your iPhone.",
    },
    "no_session_named": {"zh": "没有指明是哪个会话", "en": "No session was specified"},
    "session_gone": {"zh": "这个会话已经不在了", "en": "That session no longer exists"},
    "task_server_no_reply": {"zh": "Mac 上的任务服务没响应，稍后再试", "en": "The task server on the Mac isn't responding; try again later"},
    "task_server_error": {"zh": "Mac 上的任务服务出错了，稍后再试", "en": "The task server on the Mac hit an error; try again later"},
    "model_unusable": {"zh": "这个模型 / 强度用不了", "en": "That model / effort level can't be used"},
    "provider_unusable": {"zh": "这个 AI 接口现在用不了", "en": "That AI provider can't be used right now"},
    "diff_not_named": {"zh": "没有指明要看哪一份改动", "en": "No change was specified"},
    "diff_gone": {"zh": "这份改动的详情已经不在了", "en": "The details of that change are gone"},
    "diff_failed": {"zh": "取改动详情失败，稍后再试", "en": "Couldn't load the change details; try again later"},
    "image_no_session": {"zh": "没有指明发到哪个会话", "en": "No session was specified for the image"},
    "image_empty": {"zh": "图片是空的", "en": "The image is empty"},
    "image_bad_size": {"zh": "图片尺寸不对", "en": "The image dimensions are wrong"},
    "image_bad_reply": {"zh": "任务服务的回复不对", "en": "The task server sent an unexpected reply"},
    "image_upload_failed": {"zh": "图片没传上去", "en": "The image didn't upload"},
    "image_not_named": {"zh": "没有指明要看哪张图", "en": "No image was specified"},
    "image_fetch_failed": {"zh": "取图片失败，稍后再试", "en": "Couldn't load the image; try again later"},
    "image_server_old": {
        "zh": "Mac 上的任务服务版本旧，不认图片：在 Mac 控制台重启一下任务服务",
        "en": "The task server on the Mac is too old for images: restart it from the Mac console",
    },
    "image_gone": {"zh": "这张图（或这个会话）已经不在了", "en": "That image (or session) no longer exists"},
    "agent_image_one": {"zh": "发来一张图", "en": "Sent you an image"},
    "agent_image_many": {"zh": "发来{count}张图", "en": "Sent you {count} images"},
    "agent_image_some": {"zh": "发来几张图", "en": "Sent you some images"},
    # 选项目（2026-11-28）
    "project_bad_id": {
        "zh": "这个项目不在列表里了，请刷新再选",
        "en": "That project isn't in the list any more. Refresh and pick again.",
    },
    "project_access_failed": {
        "zh": "申请没发出去，稍后再试",
        "en": "The request couldn't be sent. Try again shortly.",
    },
    "project_open_failed": {
        "zh": "这个项目现在打不开",
        "en": "That project can't be opened right now.",
    },
    # 英文要手机本机语音（2026-11-28）：网关这边的火山识别 / 合成是中文优先的。
    "lang_needs_client_speech": {
        "zh": "英文需要用手机本机的语音识别和播报，网关这边的火山语音是中文的。",
        "en": "English needs on-device speech recognition and speech on the phone. The gateway's Volcano "
        "speech is Chinese-first, so turn on on-device speech in Settings for English.",
    },
    # 云端语音没配（2026-11-29）：.env 里火山凭据空着，网关这边听不了也说不了。
    # 一条连接只发一次（ws_server.CloudSpeechNotice），手机和 Mac 各一句（Mac 版没有本机语音）。
    "cloud_speech_off_phone": {
        "zh": "这台 Mac 没有配置云端语音（火山引擎），网关这边听不了、也念不了，文字照常显示。"
        "要用语音：在 iPhone 的设置里把「识别」和「播报」都选「手机本机」（本机识别要 iOS 26 以上）；"
        "或者在 Mac 的 .env 里填上 VOLC_APP_ID 和 VOLC_ACCESS_TOKEN，再重启网关。",
        "en": "Cloud speech (Volcano Engine) isn't set up on this Mac, so the gateway can't listen or speak; "
        "text still shows as usual. For voice, set both Recognition and Speech to On This Phone in the "
        "iPhone's Settings (on-device recognition needs iOS 26 or later), or add VOLC_APP_ID and "
        "VOLC_ACCESS_TOKEN to .env on the Mac and restart the gateway.",
    },
    "cloud_speech_off_mac": {
        "zh": "这台 Mac 没有配置云端语音（火山引擎），Mac 版这边没有声音，文字照常显示。"
        "要用语音：在 iPhone 上用 Ahoy，把「识别」和「播报」都选「手机本机」；"
        "或者在 .env 里填上 VOLC_APP_ID 和 VOLC_ACCESS_TOKEN，再重启网关。",
        "en": "Cloud speech (Volcano Engine) isn't set up on this Mac, so the Mac app has no voice; "
        "text still shows as usual. For voice, use Ahoy on an iPhone with Recognition and Speech set to "
        "On This Phone, or add VOLC_APP_ID and VOLC_ACCESS_TOKEN to .env and restart the gateway.",
    },
    # ── taskclient.py：按住打断没成功 ─────────────────────
    "interrupt_needs_restart": {
        "zh": "打断没成功：任务服务需要重启（在 Mac 控制台的 … 菜单里）。",
        "en": "Couldn't interrupt: the task server needs a restart (from the … menu in the Mac console).",
    },
    "interrupt_unreachable": {
        "zh": "打断没成功：连不上任务服务，看看 Mac 上它还在不在跑。",
        "en": "Couldn't interrupt: can't reach the task server. Check that it's still running on the Mac.",
    },
    "interrupt_failed": {
        "zh": "打断没成功：任务服务没能停下正在做的事，稍后再按一次。",
        "en": "Couldn't interrupt: the task server couldn't stop what it was doing. Try again in a moment.",
    },
    # ── asr.py / tts.py / usage.py：横幅 ───────────────────
    "asr_quota": {
        "zh": "语音识别的额度用完了，去火山引擎控制台看一下余额。充值之后重连就能接着用。",
        "en": "The speech recognition quota is used up. Check the balance in the Volcano Engine console; reconnect after topping up.",
    },
    "asr_auth": {
        "zh": "语音识别没通过鉴权，检查一下火山引擎的 App ID 和 Access Token。",
        "en": "Speech recognition failed authentication. Check the Volcano Engine App ID and Access Token.",
    },
    "asr_other": {
        "zh": "语音识别服务出错了（错误码 {code}），暂时听不了。日志里有详细原因。",
        "en": "The speech recognition service failed (error {code}), so I can't listen for now. Details are in the log.",
    },
    "tts_quota": {
        "zh": "语音合成的额度用完了，去火山引擎控制台看一下。文字在 App 里能看到。",
        "en": "The speech synthesis quota is used up; check the Volcano Engine console. The text is in the app.",
    },
    "tts_auth": {
        "zh": "语音合成没通过鉴权（或者这个资源没开通），检查一下火山引擎的 App ID、Access Token 和语音合成的开通情况。文字在 App 里能看到。",
        "en": "Speech synthesis failed authentication (or isn't enabled). Check the Volcano Engine App ID, Access Token "
        "and that speech synthesis is enabled. The text is in the app.",
    },
    "asr_cap": {
        "zh": "今天的语音识别用量到上限了，先停用识别，明天自动恢复。要放宽的话改 .env 里的 ASR_DAILY_SECONDS_CAP 再重启网关。",
        "en": "Today's speech recognition limit is reached, so recognition is paused until tomorrow. "
        "To raise it, change ASR_DAILY_SECONDS_CAP in .env and restart the gateway.",
    },
    "tts_cap": {
        "zh": "今天的语音合成用量到上限了，回复先只出文字不出声，明天自动恢复。要放宽的话改 .env 里的 TTS_DAILY_CHARS_CAP 再重启网关。",
        "en": "Today's speech synthesis limit is reached, so replies are text-only until tomorrow. "
        "To raise it, change TTS_DAILY_CHARS_CAP in .env and restart the gateway.",
    },
    # ── notifier.py：Bark 通知 ─────────────────────────
    "bark_body_fallback": {"zh": "有个任务有结果了。", "en": "A task has a result."},
    "bark_title_waiting": {"zh": "需要你批准", "en": "Needs your approval"},
    "bark_title_done": {"zh": "任务完成", "en": "Task finished"},
    "bark_tap": {"zh": "点开听播报", "en": "Tap to hear the report"},
}


def t(key: str, lang: object = DEFAULT_LANG, **fmt: object) -> str:
    """取一句话。``lang`` 不是 en 就是中文；英文缺了退回中文。"""
    entry = MESSAGES[key]
    text = entry.get(normalize_lang(lang)) or entry[LANG_ZH]
    return text.format(**fmt) if fmt else text


# 中文固定句 → 键。只收不带占位符的条目（带占位符的拼好之后认不回来）。
_ZH_INDEX: dict[str, str] = {
    entry[LANG_ZH]: key for key, entry in MESSAGES.items() if "{" not in entry[LANG_ZH]
}


def localize(text: str, lang: object = DEFAULT_LANG) -> str:
    """一句中文固定句 → 这条连接该说的那句。中文、不认识的原样返回。"""
    if not is_en(lang):
        return text
    key = _ZH_INDEX.get(text)
    return t(key, lang) if key else text
