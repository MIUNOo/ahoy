# SPDX-License-Identifier: AGPL-3.0-only
"""两个包各带一份的模块必须一字不差（2026-12-09）。

``voice_gateway`` 和 ``task_server`` 是两个互不依赖的包，这几样两边都要用，于是各带一份。
改了一边忘了另一边，就会出现「网关和任务服务对同一件事的做法不一样」——这里钉住。
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PAIRS = [
    ("task_server/src/task_server/fsperm.py", "voice_gateway/src/voice_gateway/fsperm.py"),
    ("task_server/src/task_server/wincred.py", "voice_gateway/src/voice_gateway/wincred.py"),
    ("task_server/src/task_server/servicelog.py", "voice_gateway/src/voice_gateway/servicelog.py"),
    ("task_server/tests/private_files.py", "voice_gateway/tests/private_files.py"),
]


@pytest.mark.parametrize("ours,theirs", PAIRS)
def test_copies_are_identical(ours, theirs):
    a, b = REPO / ours, REPO / theirs
    if not b.exists():
        pytest.skip(f"只装了 task_server 这一个包，仓库里没有 {theirs}")
    # 按行比：行尾在不同系统的检出里可能不一样。
    assert a.read_text(encoding="utf-8").splitlines() == b.read_text(encoding="utf-8").splitlines()


def test_gateway_reads_the_names_this_package_writes():
    """``keystore`` 存进凭据管理器的名字，就是网关去读的名字。"""
    from task_server import keystore

    path = REPO / "voice_gateway/src/voice_gateway/keychain_secrets.py"
    if not path.exists():
        pytest.skip("只装了 task_server 这一个包，仓库里没有 voice_gateway")
    text = path.read_text(encoding="utf-8")
    for service, account in keystore.FIXED_ITEMS.values():
        assert f'"{service}", "{account}"' in text
