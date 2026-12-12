# SPDX-License-Identifier: AGPL-3.0-only
"""task-server 的日志渲染器：没装 colorama 的 Windows 上也得起得来（2026-12-11，Windows 安装包）。"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import structlog

from task_server import __main__ as entry

SRC = Path(__file__).resolve().parents[1] / "src"
EVENT = {"event": "hello", "level": "info", "timestamp": "12:00:00"}


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows 上建带颜色的渲染器会给整个测试进程装上 colorama；Windows 的情形在下面的子进程里测",
)
def test_with_a_standard_output_it_is_coloured_as_before():
    """macOS / Linux：和以前写死 ``colors=True`` 的输出一字不差。"""
    rendered = entry._console_renderer()(None, "info", dict(EVENT))
    assert rendered == structlog.dev.ConsoleRenderer(colors=True)(None, "info", dict(EVENT))
    assert "\x1b[" in rendered


def test_without_a_standard_output_there_are_no_colour_codes(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    rendered = entry._console_renderer()(None, "info", dict(EVENT))
    assert "hello" in rendered and "\x1b[" not in rendered


@pytest.mark.parametrize("colorama_missing", [True, False])
def test_logging_comes_up_with_or_without_colorama(tmp_path, colorama_missing):
    """在子进程里配日志。导入不了 colorama 的那一种：以前 Windows 上这里抛 SystemError，服务起不来。"""
    block = 'sys.modules["colorama"] = None  # import colorama -> ImportError' if colorama_missing else ""
    code = textwrap.dedent(f"""
        import sys
        {block}
        sys.path.insert(0, {str(SRC)!r})
        import structlog
        from task_server.__main__ import configure_logging
        configure_logging("INFO")
        structlog.get_logger("t").info("logging is up")
    """)
    env = dict(os.environ, SPEECH2AGENT_ROOT=str(tmp_path), PYTHONIOENCODING="utf-8")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert done.returncode == 0, done.stderr
    assert "logging is up" in done.stdout
    if os.name == "nt" and colorama_missing:
        assert "\x1b[" not in done.stdout, "没有 colorama 的 Windows 上不该有颜色转义"
