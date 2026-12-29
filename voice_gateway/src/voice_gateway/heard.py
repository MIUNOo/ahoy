# SPDX-License-Identifier: AGPL-3.0-only
"""识别出来的字里，哪些算「听到了话」（2026-12-29）。

手机本机识别偶尔会把一声咳嗽、一阵风声定稿成「.....」，或者在真话前面带一串标点
（「., what's up?」「, to., hello to me.」）。前者不是指令，后者那串标点也不该原样派给
agent。已经发布的 App 会一直这么送，所以网关自己把关。
"""

from __future__ import annotations

import re

_SOFT = r",;?，。、；：！？…·"
_LEADING_JUNK = re.compile(
    rf"""^(?:
        \s+
      | [{_SOFT}]+
      | \.{{2,}}(?![./\\])              # 省略号；../x、.../x 是路径，不动
      | \.(?=[\s{_SOFT}:!])             # 单独一个点；.env、.5、./x 不动
      | [:!]+(?=[\s.{_SOFT}])           # :8080、!important 不动
      | [-–—]+(?=\s)                    # -v、--help 不动
    )+""",
    re.VERBOSE,
)


def has_words(text: str) -> bool:
    """有没有字母或数字——任何文字都算（中文、日文、阿拉伯文……），只有标点符号的不算。"""
    return any(ch.isalnum() for ch in text)


def strip_leading_junk(text: str) -> str:
    """去掉开头的杂标点。引号、``.env``、``.5``、路径、命令行参数原样留着。"""
    return _LEADING_JUNK.sub("", text).strip()
