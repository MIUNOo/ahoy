# SPDX-License-Identifier: AGPL-3.0-only
"""把执行结果整理成适合朗读的播报稿。

这里**不再调一次模型**。执行任务时的系统提示已经要求 Claude
「用两三句中文总结你做了什么，这段话会被念给用户听」，所以拿到的文本本身
就已经是口语化的摘要。再走一次 LLM 只会增加延迟、成本和不确定性。

本模块只做确定性的清理：Markdown 记号、代码块、长路径、URL 这些东西
在屏幕上没问题，念出来就是灾难。以及控制长度 —— 没人想在电话里听三分钟。
任务做完时的回复例外：念全文（:func:`reply_to_speech`），见 REPLY_SPEECH_MAX_CHARS。
"""

from __future__ import annotations

import re

# 电话里念稿的舒适上限。超过就在句子边界截断。
DEFAULT_MAX_CHARS = 180

# 按 7 听完整计划时的上限。比播报稿宽得多 —— 用户要的就是"全文" —— 但
# 仍然要有上限：电话里没有暂停键也没有滚动条，一段没有尽头的朗读比截断更难受。
PLAN_SPEECH_MAX_CHARS = 1000

# 任务做完时念 agent 的完整回复（2026-11-08）。180 字是按「Claude 听话、只写两三句」
# 定的；Kimi 这类第三方模型不太守这条系统提示，回复动辄几百字、满是列表和表格，
# 180 字一刀下去用户只听到开头一两句，紧接着就是「汇报完毕」，以为说完了。
# 上限和「按 7 听完整计划」取同一个数：中文一秒四五个字，1000 字是三四分钟——
# 已经是能耐着性子听完的极限，再长就该看屏幕了。
REPLY_SPEECH_MAX_CHARS = PLAN_SPEECH_MAX_CHARS
# 超过上限时在句子边界停下、补这一句，别让用户以为念完了（2026-11-08）。
REPLY_CONTINUES = "后面还有，看屏幕吧。"
# 代码块、表格念出来就是一串符号，换成一句话（2026-11-08）。
CODE_PLACEHOLDER = "（代码略，看屏幕）"
TABLE_PLACEHOLDER = "（表格略，看屏幕）"

# 没闭合的代码块（回复被截断、或者模型漏写了结尾的 ```）一直吞到末尾。
_CODE_BLOCK = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
# 表格的分隔行：| --- | :---: |，两侧竖线可有可无。
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
_HRULE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_BLOCKQUOTE = re.compile(r"^\s*(?:>\s?)+", re.MULTILINE)
_CHECKBOX = re.compile(r"^(\s*(?:[-*+]|\d+\.)\s+)\[[ xX]\]\s*", re.MULTILINE)
_STRIKE = re.compile(r"~~(.+?)~~", re.DOTALL)
_HTML_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
# 表情符号：系统语音会把 ✅ 念成「白色重勾符号」。
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]")
_CJK = re.compile(r"[\u4e00-\u9fff]")
# 行尾已经有这些标点就不再补句号。
_LINE_END_PUNCT = "。！？；.!?;：:，,、"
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


def _replace_tables(text: str) -> str:
    """Markdown 表格整块换成一句「表格略」（2026-11-08）。

    以分隔行（``|---|---|``）认表：它上面那行是表头，下面连着的带竖线的行是表身。
    """
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _TABLE_SEPARATOR.match(line) and "-" in line and (
            "|" in line or (out and "|" in out[-1])
        ):
            if out and "|" in out[-1]:
                out.pop()  # 表头
            i += 1
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                i += 1
            out.append(TABLE_PLACEHOLDER)
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _end_lines(text: str) -> str:
    """多行文本里没标点结尾的行补个句号（2026-11-08）。

    列表项、标题通常不带句号，空白一合并就成了「第一项 第二项 第三项」一口气念完，
    截断时也找不到句子边界。补上之后念着有停顿，截断也能停在一项的末尾。
    """
    out: list[str] = []
    for line in text.split("\n"):
        stripped = line.rstrip()
        if stripped.strip() and stripped[-1] not in _LINE_END_PUNCT:
            stripped += "。" if _CJK.search(stripped) else "."
        out.append(stripped)
    return "\n".join(out)


def clean_for_speech(text: str) -> str:
    """只清洗不限长：Markdown 换成念得出来的人话。"""
    if not text or not text.strip():
        return ""

    cleaned = _CODE_BLOCK.sub(f"\n{CODE_PLACEHOLDER}\n", text)
    cleaned = _HTML_BREAK.sub("\n", cleaned)
    cleaned = _replace_tables(cleaned)
    cleaned = "\n".join(l for l in cleaned.split("\n") if not _HRULE.match(l))
    cleaned = _BLOCKQUOTE.sub("", cleaned)
    cleaned = _CHECKBOX.sub(r"\1", cleaned)
    cleaned = _MD_LINK.sub(r"\1", cleaned)
    cleaned = _URL.sub("一个链接", cleaned)
    cleaned = _INLINE_CODE.sub(r"\1", cleaned)
    cleaned = _MD_HEADING.sub("", cleaned)
    cleaned = _MD_LIST.sub("", cleaned)
    cleaned = _MD_EMPHASIS.sub(r"\2", cleaned)
    cleaned = _STRIKE.sub(r"\1", cleaned)
    cleaned = _PATH.sub(_shorten_path, cleaned)
    cleaned = _EMOJI.sub("", cleaned)
    if "\n" in cleaned.strip():
        cleaned = _end_lines(cleaned)
    return _WHITESPACE.sub(" ", cleaned).strip()


def to_speech(text: str, *, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """把任意结果文本整理成可朗读的一段话。"""
    return _truncate_at_sentence(clean_for_speech(text), max_chars)


def reply_to_speech(text: str, *, max_chars: int = REPLY_SPEECH_MAX_CHARS) -> str:
    """任务做完时念 agent 的完整回复（2026-11-08）。

    和 :func:`to_speech` 的区别：上限宽得多，而且真超了不会悄悄截掉——停在句子
    边界，再补一句 :data:`REPLY_CONTINUES`，否则后面紧跟的「汇报完毕」会让人以为
    已经念完了。
    """
    cleaned = clean_for_speech(text)
    if len(cleaned) <= max_chars:
        return cleaned
    window = cleaned[:max_chars]
    cut = max(window.rfind(ch) for ch in _SENTENCE_END)
    if cut <= max_chars // 3:
        # 没有像样的句号，退一步停在逗号、顿号上——也比切在半个词中间强。
        cut = max(window.rfind(ch) for ch in "，,、：:")
    head = window[: cut + 1] if cut > max_chars // 3 else window.rstrip() + "…"
    return f"{head.rstrip()} {REPLY_CONTINUES}"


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
    reply_max_chars: int = REPLY_SPEECH_MAX_CHARS,
) -> str:
    """生成最终要念给用户听的那段话。

    四种情形各有话术：需要授权、成功、失败、以及模型没给出总结时的兜底。
    成功时念 agent 的完整回复，上限是 ``reply_max_chars``（2026-11-08）。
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

    body = reply_to_speech(result_text, max_chars=reply_max_chars)
    if body:
        return body

    # 模型没给总结时，用改动清单兜底，总比沉默强
    changes = describe_changes(changed_files)
    if changes:
        return to_speech(f"任务完成，{changes}。", max_chars=max_chars)
    return to_speech(f"任务完成：{instruction}", max_chars=max_chars)
