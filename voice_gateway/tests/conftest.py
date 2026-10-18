# SPDX-License-Identifier: AGPL-3.0-only
"""全体测试共用的隔离：用量账本和 TTS 缓存都不许碰仓库里的真目录。

真目录里存的是真实花费和真实合成出来的音频——单测往里写一个假账或者一段
假音频（``b"\\x33" * 320``），以后每次命中缓存都会念出一段噪音。
"""

from __future__ import annotations

import pytest

from voice_gateway import usage
from voice_gateway.config import settings


@pytest.fixture(autouse=True)
def _isolate_usage_and_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(usage, "_ledger", usage.UsageLedger(None, owner="test"))
    monkeypatch.setattr(settings, "usage_dir", str(tmp_path / "usage"))
    monkeypatch.setattr(settings, "tts_cache_dir", str(tmp_path / "tts-cache"))
    yield
