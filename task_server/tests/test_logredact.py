# SPDX-License-Identifier: AGPL-3.0-only
"""日志里不记对话内容（2026-11-30，开源前）：默认只记长度，``LOG_CONVERSATION=true`` 才记原文。

任务服务日志会写派给 agent 的指令、会话标题、agent 的提问；报 bug 时整份附上就是一份对话记录。
"""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from task_server import config
from task_server.config import Settings
from task_server.logredact import said
from task_server.store import TaskStore

TITLE = "给 payroll 系统加个导出按钮"


def test_flag_is_off_by_default(monkeypatch):
    monkeypatch.delenv("LOG_CONVERSATION", raising=False)
    assert Settings(_env_file=None).log_conversation is False


def test_off_logs_only_the_length(monkeypatch):
    monkeypatch.setattr(config.settings, "log_conversation", False)
    assert said(TITLE, 3) == f"<hidden, {len(TITLE)} chars>"
    assert said(None) is None


def test_on_logs_the_text(monkeypatch):
    monkeypatch.setattr(config.settings, "log_conversation", True)
    assert said(TITLE) == TITLE
    assert said(TITLE, 3) == TITLE[:3]


@pytest.mark.parametrize("on", [False, True])
def test_new_session_line_follows_the_flag(tmp_path, monkeypatch, on):
    monkeypatch.setattr(config.settings, "log_conversation", on)
    store = TaskStore(tmp_path / "tasks.db")
    try:
        with capture_logs() as logs:
            store.create_session(workdir=str(tmp_path), title=TITLE)
    finally:
        store.close()
    line = next(e for e in logs if e.get("event") == "新建会话")
    assert line["title"] == (TITLE if on else f"<hidden, {len(TITLE)} chars>")
