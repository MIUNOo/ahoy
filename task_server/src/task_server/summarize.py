# SPDX-License-Identifier: AGPL-3.0-only
"""把执行结果整理成适合朗读的播报稿。

这里**不再调一次模型**。执行任务时的系统提示已经要求 Claude
「用两三句中文总结你做了什么，这段话会被念给用户听」，所以拿到的文本本身
就已经是口语化的摘要。再走一次 LLM 只会增加延迟、成本和不确定性。

本模块只做确定性的清理：Markdown 记号、代码块、长路径、URL 这些东西
在屏幕上没问题，念出来就是灾难。以及控制长度 —— 没人想在电话里听三分钟。
"""

from __future__ import annotations

import re

# 电话里念稿的舒适上限。超过就在句子边界截断。
DEFAULT_MAX_CHARS = 180

# 按 7 听完整计划时的上限。比播报稿宽得多 —— 用户要的就是"全文" —— 但
# 仍然要有上限：电话里没有暂停键也没有滚动条，一段没有尽头的朗读比截断更难受。
PLAN_SPEECH_MAX_CHARS = 1000

_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)
_MD_LIST = re.compile(r"^\s*[-*+]\s+|^\s*\d+\.\s+", re.MULTILINE)
# 只处理星号强调，**不碰下划线**。
# 下划线在这个场景里几乎总是标识符的一部分（voice_gateway、__init__、
# task_server），而按 Markdown 规则处理会把两个标识符之间的整段文本当成斜体
# 吞掉中间的下划线 —— 实测把「voice_gateway 的 src 目录…voice_gateway 包」
# 变成了「voicegateway 的 src 目录…voicegateway 包」。
# 模型写的口语总结里出现真正下划线斜体的概率，远低于出现标识符的概率。
_MD_EMPHASIS = re.compile(r"(\*\*|\*)(.+?)\1", re.DOTALL)
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
# 至少两级的路径才算路径，避免把「读/写」这类词误伤
_PATH = re.compile(r"(?:[A-Za-z]:)?(?:[/\\][\w.\-]+){2,}")
_WHITESPACE = re.compile(r"\s+")

# 中英文的句子结束标记，用于在自然停顿处截断
_SENTENCE_END = "。！？；.!?;"


def _shorten_path(match: re.Match[str]) -> str:
    """长路径只念文件名 —— 念全路径既冗长又根本听不清。"""
    raw = match.group(0)
    tail = re.split(r"[/\\]", raw)[-1]
    return tail or raw


def to_speech(text: str, *, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """把任意结果文本整理成可朗读的一段话。"""
    if not text or not text.strip():
        return ""

    cleaned = _CODE_BLOCK.sub(" ", text)
    cleaned = _MD_LINK.sub(r"\1", cleaned)
    cleaned = _URL.sub("一个链接", cleaned)
    cleaned = _INLINE_CODE.sub(r"\1", cleaned)
    cleaned = _MD_HEADING.sub("", cleaned)
    cleaned = _MD_LIST.sub("", cleaned)
    cleaned = _MD_EMPHASIS.sub(r"\2", cleaned)
    cleaned = _PATH.sub(_shorten_path, cleaned)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip()

    return _truncate_at_sentence(cleaned, max_chars)


def _truncate_at_sentence(text: str, max_chars: int) -> str:
    """超长时在最后一个完整句子处截断，宁可少说也不要说半句。"""
    if len(text) <= max_chars:
        return text

    window = text[:max_chars]
    cut = max(window.rfind(ch) for ch in _SENTENCE_END)
    if cut > max_chars // 3:
        return window[: cut + 1]
    return window.rstrip() + "…"


def describe_changes(changed_files: list[str], *, max_named: int = 3) -> str:
    """把改动的文件列成一句人话，不念完整路径。"""
    if not changed_files:
        return ""
    names = [re.split(r"[/\\]", p)[-1] for p in changed_files]
    if len(names) == 1:
        return f"改了 {names[0]}"
    if len(names) <= max_named:
        return "改了 " + "、".join(names)
    head = "、".join(names[:max_named])
    return f"改了 {head} 等 {len(names)} 个文件"


def build_announcement(
    *,
    instruction: str,
    ok: bool,
    result_text: str = "",
    error: str = "",
    changed_files: list[str] | None = None,
    pending_action: str = "",
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """生成最终要念给用户听的那段话。

    四种情形各有话术：需要授权、成功、失败、以及模型没给出总结时的兜底。
    """
    changed_files = changed_files or []

    if pending_action:
        return to_speech(
            f"任务需要你确认才能继续。{pending_action}。要我继续吗？",
            max_chars=max_chars,
        )

    if not ok:
        reason = to_speech(error or "没有更多信息", max_chars=max_chars // 2)
        return to_speech(f"任务没能完成。{reason}", max_chars=max_chars)

    body = to_speech(result_text, max_chars=max_chars)
    if body:
        return body

    # 模型没给总结时，用改动清单兜底，总比沉默强
    changes = describe_changes(changed_files)
    if changes:
        return to_speech(f"任务完成，{changes}。", max_chars=max_chars)
    return to_speech(f"任务完成：{instruction}", max_chars=max_chars)
