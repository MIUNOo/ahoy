# SPDX-License-Identifier: AGPL-3.0-only
"""「只有我自己能读写」在各系统上是真的（2026-12-09，fsperm.py）。

macOS / Linux 看权限位；Windows 看访问控制表（见 ``private_files.assert_private``）。本机口令、
允许的文件夹名单都靠它：手机那一侧和同一台机器上的别的用户都读不到、改不了。
"""

from __future__ import annotations

import os

from private_files import assert_private, loosen

from task_server.allowlist import AllowList
from task_server.api import load_console_token
from task_server.fsperm import restrict_to_user


def test_file_and_directory(tmp_path):
    f = tmp_path / "secret.txt"
    f.write_text("x")
    d = tmp_path / "private"
    d.mkdir()
    assert restrict_to_user(f) and restrict_to_user(d, directory=True)
    assert_private(f)
    assert_private(d, directory=True)
    # 还读得了、写得了自己的东西。
    assert f.read_text() == "x"
    (d / "inner.txt").write_text("y")
    assert (d / "inner.txt").read_text() == "y"


def test_loosened_file_is_tightened_again(tmp_path):
    f = tmp_path / "secret.txt"
    f.write_text("x")
    loosen(f)
    assert restrict_to_user(f)
    assert_private(f)


def test_missing_path_reports_failure(tmp_path):
    assert restrict_to_user(tmp_path / "nope") is False


def test_console_token_file_is_private(tmp_path):
    path = tmp_path / "data" / "console_token"
    token = load_console_token(path)
    assert len(token) >= 32 and path.read_text(encoding="utf-8") == token
    assert_private(path)
    assert load_console_token(path) == token


def test_allowed_dirs_file_is_private(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    store = tmp_path / "data" / "allowed_dirs.json"
    al = AllowList(store, env=[])
    al.bind_session("s1", project)
    assert_private(store)
    loosen(store)
    al.bind_session("s2", project)
    assert_private(store)
    assert os.path.exists(store)
