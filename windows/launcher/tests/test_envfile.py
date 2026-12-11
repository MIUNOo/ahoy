# SPDX-License-Identifier: AGPL-3.0-only
"""The settings file: what the launcher writes is exactly what the services read."""

from __future__ import annotations

import pytest
from pydantic_settings import BaseSettings, SettingsConfigDict

from ahoy_launcher import envfile


def as_the_services_read(path) -> dict[str, str]:
    """Load the file the way voice_gateway.config / task_server.config do (pydantic-settings)."""

    class Settings(BaseSettings):
        model_config = SettingsConfigDict(env_file=path, env_file_encoding="utf-8", extra="ignore")
        ws_auth_token: str = ""
        ws_host: str = "unset"
        task_server_host: str = "unset"
        allowed_dirs: str = ""

    loaded = Settings()
    return loaded.model_dump()


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in ("WS_AUTH_TOKEN", "WS_HOST", "TASK_SERVER_HOST", "ALLOWED_DIRS", "WS_PORT", "TASK_SERVER_PORT"):
        monkeypatch.delenv(key, raising=False)


def test_first_run_creates_token_and_loopback_task_server(tmp_path):
    path = tmp_path / ".env"
    added = envfile.ensure_defaults(path)
    assert set(added) == {"WS_AUTH_TOKEN", "WS_HOST", "TASK_SERVER_HOST", "ALLOWED_DIRS"}
    seen = as_the_services_read(path)
    assert len(seen["ws_auth_token"]) >= 32
    assert seen["task_server_host"] == "127.0.0.1"
    assert seen["ws_host"] == "0.0.0.0"
    assert seen["allowed_dirs"] == ""


def test_second_run_keeps_the_token_the_phone_already_knows(tmp_path):
    path = tmp_path / ".env"
    envfile.ensure_defaults(path)
    token = envfile.read(path)["WS_AUTH_TOKEN"]
    before = path.read_text(encoding="utf-8")
    assert envfile.ensure_defaults(path) == []
    assert path.read_text(encoding="utf-8") == before
    assert envfile.read(path)["WS_AUTH_TOKEN"] == token


def test_two_first_runs_make_different_tokens(tmp_path):
    envfile.ensure_defaults(tmp_path / "a.env")
    envfile.ensure_defaults(tmp_path / "b.env")
    assert envfile.read(tmp_path / "a.env")["WS_AUTH_TOKEN"] != envfile.read(tmp_path / "b.env")["WS_AUTH_TOKEN"]


def test_set_values_keeps_other_lines_and_removes_duplicates(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# my notes\nLOG_LEVEL=DEBUG\nALLOWED_DIRS=C:\\old\n\nexport ALLOWED_DIRS=C:\\older\nVOLC_APP_ID=abc\n",
        encoding="utf-8",
    )
    envfile.set_values(path, {"ALLOWED_DIRS": r"C:\code\one;D:\two"})
    text = path.read_text(encoding="utf-8")
    assert text.splitlines() == ["# my notes", "LOG_LEVEL=DEBUG", r"ALLOWED_DIRS=C:\code\one;D:\two", "", "VOLC_APP_ID=abc"]
    assert as_the_services_read(path)["allowed_dirs"] == r"C:\code\one;D:\two"


@pytest.mark.parametrize("value", [
    r"C:\Users\alice\code\my project",
    r"C:\Users\alice\code\caf" + "\u00e9" + r";D:\work\app",
    r"\\server\share\team project",
    r"C:\code\it's-here",
    r"C:\code\100%\a&b (copy)",
    r"C:\code\hash#tag",
    "/Users/alice/code/my project",
])
def test_ordinary_folder_names_come_back_exactly(tmp_path, value):
    path = tmp_path / ".env"
    envfile.set_values(path, {"ALLOWED_DIRS": value})
    assert as_the_services_read(path)["allowed_dirs"] == value
    assert envfile.read(path)["ALLOWED_DIRS"] == value


@pytest.mark.parametrize("value", [
    r"C:\work\app #2",          # would be cut at " #": a different folder
    "C:\\work\\app\t#2",
    r"C:\work\${USERNAME}",     # would be expanded
    r"'C:\work\app'",           # quotes would be taken off
    '"C:\\work\\app"',
    "C:\\work\\app\nALLOWED_DIRS=C:\\",  # a second line
    r" C:\work\app",
    "C:\\work\\app ",
])
def test_values_that_would_change_meaning_are_refused_and_nothing_is_written(tmp_path, value):
    path = tmp_path / ".env"
    envfile.set_values(path, {"ALLOWED_DIRS": r"C:\code\safe", "WS_AUTH_TOKEN": "t" * 40})
    before = path.read_bytes()
    with pytest.raises(envfile.EnvValueError):
        envfile.set_values(path, {"ALLOWED_DIRS": value})
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == [".env"], "no temporary file is left behind"
    assert as_the_services_read(path)["allowed_dirs"] == r"C:\code\safe"


def test_environment_variable_wins_like_in_the_services(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    envfile.set_values(path, {"WS_PORT": "9000"})
    values = envfile.read(path)
    assert envfile.port(values, "WS_PORT", 8092) == 9000
    monkeypatch.setenv("WS_PORT", "9100")
    assert envfile.port(values, "WS_PORT", 8092) == 9100
    monkeypatch.setenv("WS_PORT", "not-a-number")
    assert envfile.port(values, "WS_PORT", 8092) == 8092


def test_missing_file_reads_as_empty(tmp_path):
    assert envfile.read(tmp_path / "nope.env") == {}
