# SPDX-License-Identifier: AGPL-3.0-only
"""回声兜底：agent 自己刚念过的话，不能被当成指令派出去（2026-09-29）。

半双工的门（``gate.voice_gate_open`` + 会话里的播放估计）是第一道防线：agent
在说、App 还在播、念完之后的回声保护期，门都关着。但回声还能从别的缝钻进来
——保护期不够长、扬声器外放、蓝牙耳机多出来的几百毫秒延迟。真机上钻进来过：
手机还在播汇报的结尾，门已经开了，ASR 定稿「汇报完毕。」被当成新指令派了
出去（2026-09-29 12:33:58）。

这里是第二道：ASR 定稿之后、派发之前，拿这句话去比 agent **最近念过的几句**，
像回声就丢掉。

规则（``u`` = 听到的这句、``s`` = agent 念过的一句，都先去掉标点空白、全角转
半角、转小写）：

1. **整句相同**（只差标点也算）：``u == s``。「在呢，你说。」「好，批准了，继续
   干活。」这类固定句整句念、整句回声，这条最常中。短到 1~3 个字的 ``u`` 还要
   求开口时刻紧贴着那句播完（见下面的 ``ONSET_SECONDS``）。
2. **是其中一个分句**：``len(u) >= 4`` 且 ``u`` 等于 ``s`` 按标点切开后的某一段。
   汇报稿结尾的「汇报完毕。」就是这么被录回去的。
3. **是子串，并且开口紧贴着那句播完**：``len(u) >= 4``、``u`` 是 ``s`` 的子串、开口
   时刻不晚于那句估计播完之后 ``ONSET_SECONDS`` 秒。回声的尾巴总是一开门就进来。
4. **几乎相同**（ASR 把回声听错一两个字）：``len(u) >= 4``、和整句或某个分句
   长度差不超过五分之一（至少容 1 个字）、相似度 ``>= FUZZY_RATIO``，**并且**
   （2026-09-30）开口紧贴着那句播完、错的字数不超过每 8 个字 1 个——真机上用户
   接 agent 的话「删掉这个 test 文件」（agent 刚说「你说"这个 test 文件"」）
   被这一条当成回声扔过。

**取舍**（宁可让用户偶尔重说一遍，也别让 agent 自己给自己派活）：

- 1~3 个字的短回答（「好的」「嗯」「可以」）几乎从不被丢：它得和 agent 刚念的
  **整句**一模一样、并且开口紧贴着播完才算回声。agent 说「好的，那这件事就先到
  这里……」之后用户说「好的」——``u`` 只是 ``s`` 的一段开头、不足 4 个字，放行。
- 4 个字以上、恰好是 agent 刚说的原话的一截、并且在那句播完 2 秒内开口——会被当
  成回声丢掉。真人几乎不会这么快地一字不差复述一截；万一是，App 会收到一句人话
  提示「是你说的就再说一遍」，不会石沉大海。
- 窗口 ``WINDOW_SECONDS`` 从那句**估计在手机上播完**的时刻起算：ASR 出定稿要等
  门关（静音 1500ms）再加识别，蓝牙还会多几百毫秒；12 秒足够盖住，又短到不会把
  半分钟前的话翻出来比。
- 听到的比 agent 念的**多**（回声 + 用户真的指令粘成一句）不丢：里面有真指令。
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher

# 念完之后多少秒内还拿它来比（从估计在手机上播完的时刻起算）。
WINDOW_SECONDS = 12.0
# 「开口紧贴着播完」：门开的那一刻不晚于那句播完之后这么多秒。
ONSET_SECONDS = 2.0
# 子串 / 分句 / 近似规则的最短长度（去掉标点之后的字数）。
MIN_CHARS = 4
# 近似相同的阈值：4~5 个字允许错 1 个（0.8 = 4/5）。
FUZZY_RATIO = 0.8
# 近似规则最多容几个字错：每这么多个字容 1 个（至少 1 个）。8 个字以内只容 1 个，
# 16 个字容 2 个（2026-09-30，见 RecentSpeech.match 里「错的字数也有上限」）。
FUZZY_CHARS_PER_EDIT = 8
# 最多记几句。一通电话里 12 秒之内念不了这么多句。
MAX_RECENT = 16

# 分句的标点（去标点之前按它切）。
_CLAUSE_SPLIT = re.compile(r"[。！？!?；;，,、：:\n…~～]+")


def normalize(text: str) -> str:
    """去掉标点、空白、符号，全角转半角，英文转小写。"""
    text = unicodedata.normalize("NFKC", text).lower()
    return "".join(
        ch for ch in text if unicodedata.category(ch)[0] in ("L", "N")
    )


def clauses(text: str) -> list[str]:
    return [c for c in (normalize(part) for part in _CLAUSE_SPLIT.split(text)) if c]


@dataclass(slots=True)
class Spoken:
    text: str
    norm: str
    parts: list[str]
    # 估计在手机上播完的时刻（monotonic）。还在念的时候是 ``None``。
    ends_at: float | None


@dataclass(frozen=True, slots=True)
class EchoMatch:
    spoken: str
    rule: str


class RecentSpeech:
    """agent 最近念过的几句。"""

    def __init__(self) -> None:
        self._items: deque[Spoken] = deque(maxlen=MAX_RECENT)

    def started(self, text: str) -> Spoken:
        item = Spoken(text=text, norm=normalize(text), parts=clauses(text), ends_at=None)
        self._items.append(item)
        return item

    @staticmethod
    def finished(item: Spoken, ends_at: float) -> None:
        item.ends_at = ends_at

    def match(
        self, heard: str, *, onset: float | None, now: float | None = None
    ) -> EchoMatch | None:
        """``heard`` 像不像 agent 最近念过的某句的回声。``onset``：门开的时刻。"""
        u = normalize(heard)
        if not u:
            return None
        now = time.monotonic() if now is None else now
        for item in reversed(self._items):
            ends = now if item.ends_at is None else item.ends_at
            if now - ends > WINDOW_SECONDS:
                continue
            if not item.norm:
                continue
            tight = onset is None or onset <= ends + ONSET_SECONDS
            if u == item.norm and (len(u) >= MIN_CHARS or tight):
                return EchoMatch(item.text, "整句相同")
            if len(u) < MIN_CHARS:
                continue
            if u in item.parts:
                return EchoMatch(item.text, "是其中一个分句")
            if tight and u in item.norm:
                return EchoMatch(item.text, "是刚念完那句的一截")
            if not tight:
                # 近似规则只管「开口紧贴着播完」的（2026-09-30）：回声是跟着播放
                # 同时进来的，门一开就在；隔了好几秒才开口、又只是「差不多」，
                # 多半是用户在接 agent 的话。
                continue
            for cand in (item.norm, *item.parts):
                # 只认「长度差不多、错了一两个字」：长度差得多的是截了一段，
                # 那归上面的子串规则管（它要求开口紧贴着播完）。
                if abs(len(cand) - len(u)) > max(1, len(cand) // 5):
                    continue
                if SequenceMatcher(None, u, cand).ratio() < FUZZY_RATIO:
                    continue
                # 错的字数也有上限（2026-09-30）：真机上 agent 问「你说"这个 test
                # 文件"……想怎么处理」，用户答「删掉这个 test 文件」——10 个字差 2 个，
                # 相似度正好 0.8，被当成回声扔了，用户只好再说一遍。ASR 把回声听错
                # 通常是零星一个字；用户接话则是把 agent 的原话换掉一整个词。
                if _edits(u, cand) <= max(1, len(cand) // FUZZY_CHARS_PER_EDIT):
                    return EchoMatch(item.text, "几乎相同")
        return None


def _edits(a: str, b: str) -> int:
    """编辑距离（增删改各算一次）。句子都很短，朴素 DP 足够。"""
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]
