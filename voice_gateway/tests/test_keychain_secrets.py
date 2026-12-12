# SPDX-License-Identifier: AGPL-3.0-only
"""火山 / Bark 的密钥：.env 空着才看登录钥匙串（2026-12-06，见 keychain_secrets）。

钥匙串全是假的（``reader``），测试从不碰这台 Mac 的钥匙串；``security`` 那条路用假的 subprocess 钉命令行。
"""

from __future__ import annotations

import subprocess

import pytest
from structlog.testing import capture_logs

from voice_gateway import keychain_secrets
from voice_gateway.config import Settings

SECRET = "tok-very-secret-123"


def _fake(values: dict[tuple[str, str], str]):
    calls: list[tuple[str, str]] = []

    def reader(service: str, account: str) -> str | None:
        calls.append((service, account))
        return values.get((service, account))

    return reader, calls


@pytest.fixture
def clean_env(monkeypatch):
    for key in ("VOLC_APP_ID", "VOLC_ACCESS_TOKEN", "BARK_KEY", "BARK_URL"):
        monkeypatch.delenv(key, raising=False)


def test_locations_match_the_app():
    """和 App 的 ``ServiceSecrets.items`` 一字不差（那边的单测钉同样的四元组）。"""
    assert keychain_secrets.SECRETS == (
        ("volc_access_token", "VOLC_ACCESS_TOKEN", "speech2agent.volc", "access_token"),
        ("bark_key", "BARK_KEY", "speech2agent.bark", "key"),
    )


def test_fills_empty_fields_from_the_keychain(clean_env):
    settings = Settings(_env_file=None)
    reader, calls = _fake({("speech2agent.volc", "access_token"): SECRET, ("speech2agent.bark", "key"): "bk"})
    loaded = keychain_secrets.apply(settings, reader=reader)
    assert loaded == ["VOLC_ACCESS_TOKEN", "BARK_KEY"]
    assert settings.volc_access_token == SECRET
    assert settings.bark_key == "bk"
    assert calls == [("speech2agent.volc", "access_token"), ("speech2agent.bark", "key")]


def test_env_wins_so_repository_mode_is_unchanged(clean_env, monkeypatch):
    """.env / 环境变量里有值：钥匙串连问都不问。"""
    monkeypatch.setenv("VOLC_ACCESS_TOKEN", "from-env")
    monkeypatch.setenv("BARK_KEY", "bark-env")
    settings = Settings(_env_file=None)
    reader, calls = _fake({("speech2agent.volc", "access_token"): SECRET})
    assert keychain_secrets.apply(settings, reader=reader) == []
    assert settings.volc_access_token == "from-env"
    assert settings.bark_key == "bark-env"
    assert calls == []


def test_missing_items_leave_the_defaults(clean_env):
    settings = Settings(_env_file=None)
    reader, _ = _fake({})
    assert keychain_secrets.apply(settings, reader=reader) == []
    assert settings.volc_access_token == ""
    assert settings.bark_key == ""
    assert "VOLC_ACCESS_TOKEN" in settings.volc_missing


def test_keychain_token_turns_cloud_speech_on(clean_env, monkeypatch):
    monkeypatch.setenv("VOLC_APP_ID", "app-1")
    settings = Settings(_env_file=None)
    assert not settings.volc_configured
    reader, _ = _fake({("speech2agent.volc", "access_token"): SECRET})
    keychain_secrets.apply(settings, reader=reader)
    assert settings.volc_configured


def test_whitespace_only_counts_as_empty(clean_env, monkeypatch):
    monkeypatch.setenv("BARK_KEY", "   ")
    settings = Settings(_env_file=None)
    reader, _ = _fake({("speech2agent.bark", "key"): "bk"})
    assert keychain_secrets.apply(settings, reader=reader) == ["BARK_KEY"]
    assert settings.bark_key == "bk"


def test_logs_names_never_values(clean_env):
    settings = Settings(_env_file=None)
    reader, _ = _fake({("speech2agent.volc", "access_token"): SECRET})
    with capture_logs() as logs:
        keychain_secrets.apply(settings, reader=reader)
    assert logs, "读到了要记一行"
    assert SECRET not in repr(logs)
    assert "VOLC_ACCESS_TOKEN" in repr(logs)


def test_tests_never_touch_the_real_keychain():
    """conftest 把总开关关了：调 ``ws_server.main()`` 的测试也读不到这台 Mac 的钥匙串。"""
    assert keychain_secrets.ENABLED is False


def test_default_reader_is_security_on_macos(clean_env, monkeypatch):
    monkeypatch.setattr(keychain_secrets, "ENABLED", True)
    monkeypatch.setattr(keychain_secrets, "keychain_available", lambda *a, **k: True)
    seen = []

    def fake_read(service, account):
        seen.append((service, account))
        return "v" if account == "key" else None

    monkeypatch.setattr(keychain_secrets, "read_keychain", fake_read)
    settings = Settings(_env_file=None)
    assert keychain_secrets.apply(settings) == ["BARK_KEY"]
    assert settings.bark_key == "v"
    assert len(seen) == 2


def test_not_on_macos_does_nothing(clean_env, monkeypatch):
    monkeypatch.setattr(keychain_secrets, "ENABLED", True)
    monkeypatch.setattr(keychain_secrets, "keychain_available", lambda *a, **k: False)

    def boom(*_a, **_k):  # pragma: no cover - 不该被调
        raise AssertionError("不是 macOS 不该跑 security")

    monkeypatch.setattr(keychain_secrets, "read_keychain", boom)
    settings = Settings(_env_file=None)
    assert keychain_secrets.apply(settings) == []


def test_keychain_available_checks_platform(tmp_path):
    fake = tmp_path / "security"
    fake.write_text("")
    assert keychain_secrets.keychain_available("darwin", str(fake))
    assert not keychain_secrets.keychain_available("linux", str(fake))
    assert not keychain_secrets.keychain_available("darwin", str(tmp_path / "nope"))


def test_read_keychain_command_line(monkeypatch):
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(args, 0, stdout=f"{SECRET}\n".encode(), stderr=b"")

    monkeypatch.setattr(keychain_secrets.subprocess, "run", fake_run)
    assert keychain_secrets.read_keychain("speech2agent.volc", "access_token") == SECRET
    assert seen["args"] == [
        "/usr/bin/security", "find-generic-password", "-s", "speech2agent.volc", "-a", "access_token", "-w",
    ]
    assert seen["kwargs"]["capture_output"] is True


def test_read_keychain_not_found_and_errors(monkeypatch):
    monkeypatch.setattr(
        keychain_secrets.subprocess, "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 44, stdout=b"", stderr=b"not found"),
    )
    assert keychain_secrets.read_keychain("s", "a") is None

    def raise_os(*_a, **_k):
        raise OSError("no binary")

    monkeypatch.setattr(keychain_secrets.subprocess, "run", raise_os)
    assert keychain_secrets.read_keychain("s", "a") is None

    monkeypatch.setattr(
        keychain_secrets.subprocess, "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=b"  \n", stderr=b""),
    )
    assert keychain_secrets.read_keychain("s", "a") is None


def test_reader_follows_the_platform(monkeypatch):
    """macOS 读钥匙串，Windows 读凭据管理器，别的系统没有（什么都不做）。"""
    monkeypatch.setattr(keychain_secrets, "keychain_available", lambda platform=None, **k: platform == "darwin")
    assert keychain_secrets.system_reader("darwin") is keychain_secrets.read_keychain
    assert keychain_secrets.system_reader("win32") is keychain_secrets.read_wincred
    assert keychain_secrets.system_reader("linux") is None


def test_windows_reader_swallows_store_errors(monkeypatch):
    from voice_gateway import wincred

    def broken(service, account):
        raise wincred.WinCredError(5, "access denied")

    monkeypatch.setattr(wincred, "read", broken)
    with capture_logs() as logs:
        assert keychain_secrets.read_wincred("speech2agent.volc", "access_token") is None
    assert "speech2agent.volc" in repr(logs)


def test_windows_reader_uses_the_same_names(clean_env, monkeypatch):
    from voice_gateway import wincred

    stored = {("speech2agent.volc", "access_token"): SECRET}
    monkeypatch.setattr(wincred, "read", lambda service, account: stored.get((service, account)))
    settings = Settings(_env_file=None)
    assert keychain_secrets.apply(settings, reader=keychain_secrets.read_wincred) == ["VOLC_ACCESS_TOKEN"]
    assert settings.volc_access_token == SECRET


@pytest.mark.skipif(__import__("os").name != "nt", reason="要真的 Windows 凭据管理器（advapi32 的 CredReadW / CredWriteW）")
def test_real_credential_manager_round_trip():
    """网关这一份 wincred 对着真的凭据管理器：写、读、删。条目名是随机的测试名，用假值。"""
    import uuid

    from voice_gateway import wincred

    service, account = "speech2agent.test", f"pytest-gw-{uuid.uuid4().hex[:12]}"
    try:
        assert keychain_secrets.read_wincred(service, account) is None
        wincred.write(service, account, "gateway-fake-value")
        assert keychain_secrets.read_wincred(service, account) == "gateway-fake-value"
    finally:
        wincred.delete(service, account)
    assert wincred.read(service, account) is None
