# SPDX-License-Identifier: AGPL-3.0-only
"""按 3 听进度：一个会话此刻在干什么，说成一句人话（2026-10-01 第九轮）。

以前的 ``GET /status`` 是全局的：把所有会话的任务搅在一起，「正在做」的可能是
别的会话的活；等你决定只数 ``needs_confirm``，``needs_plan`` / ``needs_choice``
挂着时说「没有在等你」；也不说干了多久、刚才在干什么。

这里只看**一个会话**（App 当前绑着的那个），回答三件事：

1. 在干什么——在跑的那条指令，干了多久（按分钟说：秒级的数字电话里没人需要，
   而且分钟粒度让连按两次得到一字不差的同一句，网关可以直接回放、不再合成）；
2. 刚才在干什么——最近一次工具调用，翻成人话（「在改文件 api.py」）；
3. 有没有等你的事——这个会话里挂着的请求；别的会话在等你的，只数一个数。

**纯函数**，不碰库、不碰时钟（``now`` 由调用方给），单测直接喂数据。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from .i18n import LANG_ZH, is_en, t
from .store import Task, TaskStatus, TranscriptEvent, WAITING_STATUSES
from .summarize import to_speech

# 什么都没在做。固定句——网关把它放进 TTS 缓存，不花钱。
PROGRESS_IDLE = t("progress_idle", LANG_ZH)

# 进度里「这条指令」最多念多长。整条指令念出来太长，截到一句话能说完。
INSTRUCTION_MAX_CHARS = 30
# 「刚才在执行命令 …」里命令最多念多长。
STEP_DETAIL_MAX_CHARS = 24

# state 字段的取值：网关据此决定要不要接按键提示、要不要撤回、要不要进「重听」。
STATE_IDLE = "idle"
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_WAITING = "waiting"
# 做完了 / 出错了，汇报还没念（分发器马上会念，或者在响铃）。
STATE_UNHEARD = "unheard"

_WAITING_KIND = {
    TaskStatus.NEEDS_CONFIRM: "confirm",
    TaskStatus.NEEDS_PLAN: "plan",
    TaskStatus.NEEDS_CHOICE: "choice",
}


@dataclass(frozen=True, slots=True)
class Progress:
    spoken: str
    state: str
    task_id: str | None = None
    status: str | None = None
    # 等你的是哪一种：confirm / plan / choice（state == waiting 时才有）。
    waiting_kind: str | None = None
    # 别的会话里挂着几个等你决定的。
    others_waiting: int = 0


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def spoken_duration(seconds: float, lang: str = LANG_ZH) -> str:
    """干了多久，按分钟说。"""
    if seconds < 60:
        return t("duration_lt_minute", lang)
    minutes = int(seconds // 60)
    if minutes < 60:
        return t("duration_minutes", lang, minutes=minutes)
    hours, rest = divmod(minutes, 60)
    if rest == 0:
        return t("duration_hours", lang, hours=hours)
    return t("duration_hours_minutes", lang, hours=hours, minutes=rest)


# 英文的截断上限放宽到中文的这么多倍（2026-11-28）：同样一句话英文的字符数是中文的
# 三倍上下（见 summarize.DEFAULT_MAX_CHARS_EN 的换算）。
_EN_STRETCH = 3


def _short(text: str, limit: int, lang: str = LANG_ZH) -> str:
    if is_en(lang):
        limit *= _EN_STRETCH
    text = to_speech(text or "", max_chars=10_000, lang=lang).strip().rstrip("。.!！?？")
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _basename(path: object) -> str:
    if not isinstance(path, str) or not path:
        return ""
    return re.split(r"[/\\]", path.rstrip("/\\"))[-1]


def describe_step(event: TranscriptEvent | None, lang: str = LANG_ZH) -> str:
    """最近一次工具调用 → 「在改文件 api.py」这种半句话。没有就返回空串。"""
    if event is None or event.kind != "tool_use":
        return ""
    name = str(event.payload.get("name") or "")
    raw = event.payload.get("input")
    args: dict = raw if isinstance(raw, dict) else {}

    def with_name(key: str, value: str) -> str:
        return t(key, lang, name=value) if value else t(f"{key}_bare", lang)

    if name == "Bash":
        command = str(args.get("command") or "").strip().splitlines()
        first = command[0] if command else ""
        if not first:
            return t("step_bash_bare", lang)
        return t("step_bash", lang, detail=_short(first, STEP_DETAIL_MAX_CHARS, lang))
    if name == "Read":
        return with_name("step_read", _basename(args.get("file_path")))
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return with_name("step_edit", _basename(args.get("file_path") or args.get("notebook_path")))
    if name == "Write":
        return with_name("step_write", _basename(args.get("file_path")))
    if name in ("Grep", "Glob", "LS"):
        return t("step_search", lang)
    if name in ("WebFetch", "WebSearch"):
        return t("step_web", lang)
    if name in ("Task", "Agent"):
        return t("step_agent", lang)
    if name == "TodoWrite":
        return t("step_todo", lang)
    return t("step_tool", lang, name=name) if name else ""


def describe_session_progress(
    tasks: list[Task],
    *,
    last_step: TranscriptEvent | None = None,
    others_waiting: int = 0,
    now: datetime | None = None,
    lang: str = LANG_ZH,
) -> Progress:
    """一个会话的任务（按创建先后）→ 进度。

    优先级：在等你 > 在跑 > 排队 > 刚做完没汇报 > 空闲。等你排第一：那是唯一
    需要用户动手的状态，而且任务停在那里不会再往前走，「在做什么」就是「在等你」。

    ``lang``（2026-11-28）：问的人用什么语言（网关请求头），不是任务派下来时的语言。
    """
    now = now or datetime.now(timezone.utc)
    waiting = [t for t in tasks if t.status in WAITING_STATUSES]
    running = [t for t in tasks if t.status is TaskStatus.RUNNING]
    queued = [t for t in tasks if t.status is TaskStatus.QUEUED]
    unheard = [
        t
        for t in tasks
        if t.status in (TaskStatus.DONE, TaskStatus.FAILED)
        and not t.announced
        and (t.announcement or "").strip()
    ]

    tail: list[str] = []
    if others_waiting:
        tail.append(t("progress_others", lang, count=others_waiting))

    def done(spoken: str, state: str, task: Task | None = None, kind: str | None = None) -> Progress:
        text = " ".join([spoken, *tail]).strip()
        return Progress(
            spoken=text,
            state=state,
            task_id=task.id if task else None,
            status=str(task.status) if task else None,
            waiting_kind=kind,
            others_waiting=others_waiting,
        )

    if waiting:
        task = waiting[0]
        kind = _WAITING_KIND[task.status]
        what = _short(task.pending_action or task.announcement or task.instruction, 40, lang)
        if kind == "plan":
            spoken = t("progress_plan", lang)
        elif kind == "choice":
            spoken = t("progress_choice", lang, what=what) if what else t("progress_choice_bare", lang)
        else:
            spoken = t("progress_confirm", lang, what=what) if what else t("progress_confirm_bare", lang)
        if len(waiting) > 1:
            spoken += t("progress_waiting_many", lang, count=len(waiting))
        return done(spoken, STATE_WAITING, task, kind)

    if running:
        task = running[0]
        started = _parse_ts(task.started_at) or _parse_ts(task.created_at)
        parts = [t("progress_running", lang, what=_short(task.instruction, INSTRUCTION_MAX_CHARS, lang))]
        if started is not None:
            duration = spoken_duration(max(0.0, (now - started).total_seconds()), lang)
            parts.append(t("progress_for", lang, duration=duration))
        step = describe_step(
            last_step if last_step is not None and last_step.task_id == task.id else None, lang
        )
        if step:
            parts.append(t("progress_step", lang, step=step))
        if queued:
            parts.append(t("progress_queued_after", lang, count=len(queued)))
        return done("".join(parts), STATE_RUNNING, task)

    if queued:
        task = queued[0]
        spoken = t("progress_queued", lang, what=_short(task.instruction, INSTRUCTION_MAX_CHARS, lang))
        if len(queued) > 1:
            spoken += t("progress_queued_many", lang, count=len(queued))
        return done(spoken, STATE_QUEUED, task)

    if unheard:
        task = unheard[-1]
        what = _short(task.instruction, INSTRUCTION_MAX_CHARS, lang)
        if task.status is TaskStatus.FAILED:
            spoken = t("progress_failed", lang, what=what)
        else:
            spoken = t("progress_done", lang, what=what)
        return done(spoken, STATE_UNHEARD, task)

    return done(t("progress_idle", lang), STATE_IDLE)
