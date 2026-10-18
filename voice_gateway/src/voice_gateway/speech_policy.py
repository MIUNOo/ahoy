# SPDX-License-Identifier: AGPL-3.0-only
"""通话里什么该出声（2026-09-28）。

用户拍板：agent 干活时只报三类事——**需要你批准、出错了、做完了**。其余的
只进 transcript（App 的会话记录里看得到），不响铃、不念。

盘点过现在会被念出来的东西（见 ``docs/2026-09-28-持续通话与花费门控.md``
「实施记录」）：agent 干活过程中**主动**出声的只有播报（``report``）这一条路，
按任务状态分：

======================  ==========  ==========
状态                    类别        念不念
======================  ==========  ==========
needs_confirm           approval    念
needs_plan              approval    念
needs_choice            approval    念
failed                  error       念
done                    done        念
cancelled               ——          不念（用户自己取消的，回执已经在他说「算了」时念过）
======================  ==========  ==========

用户自己开口/按键换来的回话（「收到，我这就去办」、问进度的回答、批准后的
回执、问候语）不归这里管：那是一问一答，不是 agent 在干活时插话。
"""

from __future__ import annotations

APPROVAL = "approval"
ERROR = "error"
DONE = "done"

_CATEGORY = {
    "needs_confirm": APPROVAL,
    "needs_plan": APPROVAL,
    "needs_choice": APPROVAL,
    "failed": ERROR,
    "done": DONE,
}


def report_category(status: str | None) -> str | None:
    """这条播报属于哪一类；``None`` 表示不该出声。"""
    return _CATEGORY.get(status or "")
