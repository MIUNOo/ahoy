# SPDX-License-Identifier: AGPL-3.0-only
"""密钥在 Windows 上放凭据管理器（2026-12-09，wincred.py / keystore.py / providers.WindowsCredentialKeys）。

- 接线和命令行用一个内存里的假后端测（哪个系统上都跑）；
- **真的凭据管理器**只在 Windows 上测：写、读、覆盖、删，条目名带随机后缀，测完一定删掉。
  用的全是假值，从不碰 Ahoy 真正用的那几条。
"""

from __future__ import annotations

import io
import os
import uuid

import pytest

from task_server import keystore, providers, wincred
from task_server.providers import (
    KEYCHAIN_SERVICE,
    KeychainKeys,
    ProviderRegistry,
    WindowsCredentialKeys,
    system_key_store,
)

FAKE_SECRET = "sk-test-not-a-real-key-123"


class FakeStore:
    """和 wincred 模块同样的五个函数，存在字典里。"""

    def __init__(self, *, is_windows: bool = True, broken: bool = False) -> None:
        self.items: dict[tuple[str, str], str] = {}
        self.is_windows = is_windows
        self.broken = broken

    def available(self) -> bool:
        return self.is_windows

    def target_name(self, service: str, account: str) -> str:
        return wincred.target_name(service, account)

    def read(self, service: str, account: str) -> str | None:
        if self.broken:
            raise wincred.WinCredError(5, "access denied")
        return self.items.get((service, account))

    def exists(self, service: str, account: str) -> bool:
        return self.read(service, account) is not None

    def write(self, service: str, account: str, secret: str) -> None:
        self.items[(service, account)] = secret

    def delete(self, service: str, account: str) -> bool:
        return self.items.pop((service, account), None) is not None


class TestWiring:
    def test_key_store_reads_the_same_names_as_the_mac_keychain(self):
        store = FakeStore()
        store.write(KEYCHAIN_SERVICE, "deepseek", FAKE_SECRET)
        keys = WindowsCredentialKeys(backend=store)
        assert keys.read("deepseek") == FAKE_SECRET and keys.exists("deepseek")
        assert keys.read("kimi") is None and not keys.exists("kimi")
        assert wincred.target_name(KEYCHAIN_SERVICE, "deepseek") == "speech2agent.provider/deepseek"

    def test_a_failing_store_reads_as_no_key(self):
        keys = WindowsCredentialKeys(backend=FakeStore(broken=True))
        assert keys.read("deepseek") is None and not keys.exists("deepseek")

    def test_registry_sees_keys_from_the_store(self, tmp_path):
        store = FakeStore()
        store.write(KEYCHAIN_SERVICE, "deepseek", FAKE_SECRET)
        reg = ProviderRegistry(tmp_path / "providers.json", WindowsCredentialKeys(backend=store))
        assert reg.get("deepseek").configured
        assert not reg.get("kimi").configured

    def test_system_store_follows_the_platform(self, monkeypatch):
        monkeypatch.setattr(providers.os, "name", "nt")
        assert isinstance(system_key_store(), WindowsCredentialKeys)
        monkeypatch.setattr(providers.os, "name", "posix")
        assert isinstance(system_key_store(), KeychainKeys)


class TestKeystoreCommand:
    def run(self, argv, store, stdin=""):
        out = io.StringIO()
        code = keystore.main(argv, store=store, stdin=io.StringIO(stdin), out=out)
        return code, out.getvalue()

    def test_set_reads_stdin_and_never_prints_the_secret(self):
        store = FakeStore()
        code, text = self.run(["set", "provider", "deepseek"], store, FAKE_SECRET + "\n")
        assert code == 0 and FAKE_SECRET not in text
        assert "speech2agent.provider/deepseek" in text
        assert store.items == {(KEYCHAIN_SERVICE, "deepseek"): FAKE_SECRET}

    def test_set_strips_a_byte_order_mark_and_newline(self):
        store = FakeStore()
        self.run(["set", "bark"], store, "﻿" + FAKE_SECRET + "\r\n")
        assert store.items == {("speech2agent.bark", "key"): FAKE_SECRET}

    def test_fixed_items_match_the_gateway_table(self):
        """和 voice_gateway.keychain_secrets.SECRETS 的后两列一字不差（那边的单测钉同样的值）。"""
        assert keystore.FIXED_ITEMS == {
            "volc": ("speech2agent.volc", "access_token"),
            "bark": ("speech2agent.bark", "key"),
        }
        assert keystore.locate("volc") == ("speech2agent.volc", "access_token")
        assert keystore.locate("provider", "glm") == (KEYCHAIN_SERVICE, "glm")

    def test_empty_secret_stores_nothing(self):
        store = FakeStore()
        code, _ = self.run(["set", "volc"], store, "\n")
        assert code == 1 and store.items == {}

    def test_delete_and_status(self):
        store = FakeStore()
        store.write(KEYCHAIN_SERVICE, "kimi", FAKE_SECRET)
        code, text = self.run(["status"], store)
        assert code == 0 and FAKE_SECRET not in text
        rows = {line.split()[1] if line.startswith("provider") else line.split()[0]: line.split()[-1]
                for line in text.splitlines()}
        assert rows["kimi"] == "stored" and rows["deepseek"] == "-" and rows["volc"] == "-"
        assert "claude" not in rows, "Claude 用本机登录，没有 Key"
        assert self.run(["delete", "provider", "kimi"], store)[0] == 0 and store.items == {}
        assert "nothing stored" in self.run(["delete", "provider", "kimi"], store)[1]

    @pytest.mark.parametrize("argv", [
        ["set", "provider"], ["set", "provider", "../x"], ["set", "provider", "A B"], ["set", "volc", "extra"],
    ])
    def test_bad_names_are_refused(self, argv):
        store = FakeStore()
        code, text = self.run(argv, store, FAKE_SECRET)
        assert code == 2 and store.items == {} and FAKE_SECRET not in text

    def test_refuses_off_windows(self):
        store = FakeStore(is_windows=False)
        code, text = self.run(["set", "volc"], store, FAKE_SECRET)
        assert code == 2 and store.items == {} and "Windows" in text

    def test_interactive_prompt_is_hidden_input(self):
        class Tty(io.StringIO):
            def isatty(self):
                return True

        asked = []
        assert keystore.read_secret(Tty(""), prompt=lambda text: asked.append(text) or f" {FAKE_SECRET} ") == FAKE_SECRET
        assert asked and "hidden" in asked[0]


def test_module_imports_everywhere_and_reports_availability():
    assert wincred.available() is (os.name == "nt")
    assert wincred.MAX_BLOB_BYTES == 2560


# ── 真的凭据管理器（只在 Windows 上）────────────────────

windows_only = pytest.mark.skipif(os.name != "nt", reason="要真的 Windows 凭据管理器（advapi32 的 CredReadW / CredWriteW）")


@pytest.fixture
def real_item():
    """一条随机名字的测试条目，测完一定删掉。"""
    service, account = "speech2agent.test", f"pytest-{uuid.uuid4().hex[:12]}"
    try:
        yield service, account
    finally:
        try:
            wincred.delete(service, account)
        except OSError:
            pass


@windows_only
class TestRealCredentialManager:
    def test_round_trip_overwrite_delete(self, real_item):
        service, account = real_item
        assert wincred.read(service, account) is None and not wincred.exists(service, account)
        wincred.write(service, account, FAKE_SECRET)
        assert wincred.read(service, account) == FAKE_SECRET and wincred.exists(service, account)
        wincred.write(service, account, "second-value-密钥")
        assert wincred.read(service, account) == "second-value-密钥"
        assert wincred.delete(service, account) is True
        assert wincred.delete(service, account) is False
        assert wincred.read(service, account) is None

    def test_key_store_and_command_against_the_real_store(self, real_item):
        service, account = real_item
        keys = WindowsCredentialKeys(service=service)
        assert keys.read(account) is None
        wincred.write(service, account, FAKE_SECRET)
        assert keys.read(account) == FAKE_SECRET and keys.exists(account)

    def test_limits(self, real_item):
        service, account = real_item
        with pytest.raises(ValueError):
            wincred.write(service, account, "")
        with pytest.raises(ValueError):
            wincred.write(service, account, "x" * 2000)
        wincred.write(service, account, "x" * 1280)
        assert wincred.read(service, account) == "x" * 1280

    def test_it_shows_up_in_cmdkey(self, real_item):
        """系统自带的 cmdkey 也看得到这一条：用户能在「凭据管理器」里看见、删掉它。"""
        import subprocess

        service, account = real_item
        wincred.write(service, account, FAKE_SECRET)
        listing = subprocess.run(["cmdkey", "/list"], capture_output=True, text=True, check=False).stdout
        assert wincred.target_name(service, account) in listing
        assert FAKE_SECRET not in listing
