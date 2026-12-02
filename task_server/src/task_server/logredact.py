# SPDX-License-Identifier: AGPL-3.0-only
"""日志里的对话内容怎么记（2026-11-30，开源前）。

任务服务日志（``~/Library/Logs/speech2agent/com.speech2agent.taskserver.log``）是 launchd 直接
接住 stdout 写的纯文本，谁拿到这台 Mac 谁就能读。以前 INFO 级别会写进派给 agent 的指令、agent 的提问、
会话标题——一份报 bug 时附上的日志等于一份对话记录。

现在**凡是对话内容都经过 :func:`said`**：默认只留长度（``<hidden, 42 chars>``），
``.env`` 里 ``LOG_CONVERSATION=true`` 时才写原文（截到 ``limit``）。往日志里加一个
带用户内容的字段时，包一层 ``said(...)`` 就对了。
"""

from __future__ import annotations

from . import config


def said(text: object, limit: int | None = None) -> str | None:
    """对话内容进日志前过一道：默认只记长度，``LOG_CONVERSATION=true`` 时记原文。

    ``None`` 原样返回（字段本来就是空的，别记成「0 字」）。``limit`` 是打开时截多少字。
    """
    if text is None:
        return None
    value = str(text)
    if not config.settings.log_conversation:
        return f"<hidden, {len(value)} chars>"
    return value if limit is None else value[:limit]
