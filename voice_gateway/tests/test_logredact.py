# SPDX-License-Identifier: AGPL-3.0-only
"""日志里不记对话内容（2026-11-30，开源前）：默认只记长度，``LOG_CONVERSATION=true`` 才记原文。

网关日志是 launchd 接住 stdout 写的纯文本，报 bug 时会被整个附上；以前 INFO 级别就写着
听到的每一句话。这里钉住：开关默认关、关着时日志里只有长度、打开时原文照旧（还按 limit 截）。
"""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs
from test_dialog import FakeClient

from voice_gateway import config
from voice_gateway.config import Settings
from voice_gateway.dialog import DialogRouter
from voice_gateway.logredact import said

SECRET = "把 payroll 目录下的工资表发给我"


def test_flag_is_off_by_default(monkeypatch):
    monkeypatch.delenv("LOG_CONVERSATION", raising=False)
    assert Settings(_env_file=None).log_conversation is False


def test_flag_reads_the_environment(monkeypatch):
    monkeypatch.setenv("LOG_CONVERSATION", "true")
    assert Settings(_env_file=None).log_conversation is True


def test_off_logs_only_the_length(monkeypatch):
    monkeypatch.setattr(config.settings, "log_conversation", False)
    assert said(SECRET) == f"<hidden, {len(SECRET)} chars>"
    assert said(SECRET, 5) == f"<hidden, {len(SECRET)} chars>", "截断只在打开时有意义，长度报全长"
    assert said(None) is None
    assert said("") == "<hidden, 0 chars>"


def test_on_logs_the_text_and_truncates(monkeypatch):
    monkeypatch.setattr(config.settings, "log_conversation", True)
    assert said(SECRET) == SECRET
    assert said(SECRET, 4) == SECRET[:4]
    assert said(None) is None


@pytest.mark.parametrize("on", [False, True])
async def test_dialog_intent_line_follows_the_flag(monkeypatch, on):
    """真实的一行日志（「意图」）：关着时听到的话不进日志。"""
    monkeypatch.setattr(config.settings, "log_conversation", on)
    with capture_logs() as logs:
        await DialogRouter(FakeClient(), "1000")(SECRET)
    intent = [e for e in logs if e.get("event") == "意图"]
    assert intent, logs
    flat = repr(logs)
    if on:
        assert intent[0]["text"] == SECRET[:60]
    else:
        assert SECRET not in flat
        assert intent[0]["text"] == f"<hidden, {len(SECRET)} chars>"
