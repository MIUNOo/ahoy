# SPDX-License-Identifier: AGPL-3.0-only
"""task-server 配置测试。

只测 ``task_model`` 这一项——默认值钉在 opus，且能被环境变量覆盖。其它字段
已经在跑了这么久没出过岔子，不重复测。

``Settings(_env_file=None)``：仓库根目录可能有真的 ``.env``（本机联调用，
不入库），不隔离的话这里的默认值断言会看运行机器的脸色。
"""

from __future__ import annotations

from task_server.config import Settings


class TestTaskModel:
    def test_default_is_opus(self, monkeypatch):
        monkeypatch.delenv("TASK_MODEL", raising=False)
        assert Settings(_env_file=None).task_model == "opus"

    def test_env_var_overrides_default(self, monkeypatch):
        monkeypatch.setenv("TASK_MODEL", "claude-opus-4-8")
        assert Settings(_env_file=None).task_model == "claude-opus-4-8"

    def test_empty_string_is_a_valid_value(self, monkeypatch):
        """空字符串是「不钉，跟随用户设置」的合法配置，不是没配。"""
        monkeypatch.setenv("TASK_MODEL", "")
        assert Settings(_env_file=None).task_model == ""
