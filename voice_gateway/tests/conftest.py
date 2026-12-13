# SPDX-License-Identifier: AGPL-3.0-only
"""全体测试共用的隔离：用量账本和 TTS 缓存都不许碰仓库里的真目录。

真目录里存的是真实花费和真实合成出来的音频——单测往里写一个假账或者一段
假音频（``b"\\x33" * 320``），以后每次命中缓存都会念出一段噪音。
"""

from __future__ import annotations

import pytest

from voice_gateway import i18n

# 先于别的模块：有些模块在导入时就把目录里的句子取成常量（taskclient.INTERRUPT_NEEDS_RESTART……）。
# 测试按 macOS 的说法断言，所以在 Windows 上跑也得让这些常量是 macOS 的说法（2026-12-13：只在
# 用例里改这个开关不够，常量早在导入时就按 Windows 取好了，两处对不上）。
i18n.WINDOWS = False

from voice_gateway import keychain_secrets, usage, ws_server  # noqa: E402
from voice_gateway.config import settings  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_usage_and_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(usage, "_ledger", usage.UsageLedger(None, owner="test"))
    monkeypatch.setattr(settings, "usage_dir", str(tmp_path / "usage"))
    monkeypatch.setattr(settings, "tts_cache_dir", str(tmp_path / "tts-cache"))
    # 真推送的设备表（2026-12-05）同理：存的是 handle 和 secret，单测不许碰真目录。
    # 进程里那个推送服务也每个用例重建一次，免得上一个用例登记的设备漏到下一个。
    monkeypatch.setattr(settings, "push_store_dir", str(tmp_path / "push"))
    monkeypatch.setattr(ws_server, "_push", None)
    # 登录钥匙串（2026-12-06）：调 ws_server.main() 的用例不许读这台 Mac 上真的钥匙串。
    monkeypatch.setattr(keychain_secrets, "ENABLED", False)
    # 目录里的句子按 macOS 的说法断言（「Mac」）；Windows 上换词的那一层由
    # test_i18n_catalogue.TestWindowsWording 单独开着测。
    monkeypatch.setattr(i18n, "WINDOWS", False)
    yield
