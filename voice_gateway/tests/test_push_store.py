# SPDX-License-Identifier: AGPL-3.0-only
"""真推送的设备表（2026-12-05，设计 §2.1）：0600、原子写、换 token 作废、TTL 清理。"""

from __future__ import annotations

import json
import os
import stat

from voice_gateway.config import Settings
from voice_gateway.push import (
    STATUS_ACTIVE,
    STATUS_INVALID,
    DeviceRecord,
    PushStore,
    auth_fingerprint,
)

DEV = "dev-aaaaaaaa-1111"
AUTH = auth_fingerprint("token-1")


def _record(*, auth=AUTH, last_seen=1000.0, mode="ring", handles=None) -> DeviceRecord:
    return DeviceRecord(
        relay="https://relay.example",
        env="production",
        mode=mode,
        alert_ok=True,
        handles=handles
        if handles is not None
        else {"voip": {"handle": "h1.k1.AAAA", "secret": "c2VjcmV0LXNlY3JldC0xMjM0NTY"}},
        auth=auth,
        registered_at=900.0,
        last_seen=last_seen,
    )


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_missing_file_creates_nothing(tmp_path):
    path = tmp_path / "push" / "devices.json"
    store = PushStore(path, auth=AUTH)
    assert store.active_devices() == {}
    store.touch(DEV)
    assert not path.parent.exists(), "没有手机登记过时磁盘上一个文件都不该多"


def test_upsert_writes_0600_atomically_and_reloads(tmp_path):
    path = tmp_path / "push" / "devices.json"
    clock = Clock()
    store = PushStore(path, auth=AUTH, clock=clock)
    store.upsert(DEV, _record())
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert not (path.parent / "devices.json.tmp").exists()
    data = json.loads(path.read_text())
    assert data["v"] == 1 and DEV in data["devices"]

    again = PushStore(path, auth=AUTH, clock=clock)
    record = again.get(DEV)
    assert record is not None and record.kinds == ["voip"] and record.status == STATUS_ACTIVE


def test_replace_keeps_mode_0600_even_if_file_was_loosened(tmp_path):
    path = tmp_path / "devices.json"
    store = PushStore(path, auth=AUTH, clock=Clock())
    store.upsert(DEV, _record())
    os.chmod(path, 0o644)
    store.upsert(DEV, _record(mode="notify"))
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_auth_mismatch_is_ignored_and_pruned(tmp_path):
    """换 WS_AUTH_TOKEN 等于「所有手机解除配对」。"""
    path = tmp_path / "devices.json"
    old = PushStore(path, auth=auth_fingerprint("old-token"), clock=Clock())
    old.upsert(DEV, _record(auth=auth_fingerprint("old-token")))

    store = PushStore(path, auth=AUTH, clock=Clock())
    assert store.get(DEV) is None
    assert store.active_devices() == {}
    assert json.loads(path.read_text())["devices"] == {}, "对不上的记录要从文件里清掉"


def test_ttl_prune_on_load(tmp_path):
    path = tmp_path / "devices.json"
    clock = Clock(1000.0)
    store = PushStore(path, auth=AUTH, ttl_days=30, clock=clock)
    store.upsert(DEV, _record(last_seen=1000.0))
    store.upsert("dev-bbbbbbbb", _record(last_seen=1000.0 + 20 * 86400))

    clock.now = 1000.0 + 31 * 86400
    assert set(store.active_devices()) == {"dev-bbbbbbbb"}, "过期的在内存里也不算"
    reloaded = PushStore(path, auth=AUTH, ttl_days=30, clock=clock)
    assert set(reloaded.active_devices()) == {"dev-bbbbbbbb"}
    assert DEV not in json.loads(path.read_text())["devices"]


def test_touch_refreshes_last_seen_and_throttles_writes(tmp_path):
    path = tmp_path / "devices.json"
    clock = Clock(1000.0)
    store = PushStore(path, auth=AUTH, clock=clock)
    store.upsert(DEV, _record(last_seen=1000.0))
    clock.now = 1010.0
    store.touch(DEV)
    assert store.get(DEV).last_seen == 1010.0
    assert json.loads(path.read_text())["devices"][DEV]["last_seen"] == 1000.0, "刚写过，不必再写"
    clock.now = 1000.0 + 7200
    store.touch(DEV)
    assert json.loads(path.read_text())["devices"][DEV]["last_seen"] == 1000.0 + 7200


def test_drop_handle_marks_invalid(tmp_path):
    path = tmp_path / "devices.json"
    store = PushStore(path, auth=AUTH, clock=Clock())
    store.upsert(
        DEV,
        _record(
            handles={
                "voip": {"handle": "h1.k1.AAAA", "secret": "c2VjcmV0LXNlY3JldC0xMjM0NTY"},
                "alert": {"handle": "h1.k1.BBBB", "secret": "c2VjcmV0LXNlY3JldC0xMjM0NTY"},
            }
        ),
    )
    store.drop_handle(DEV, "voip")
    record = PushStore(path, auth=AUTH, clock=Clock()).get(DEV)
    assert record.kinds == ["alert"] and record.status == STATUS_INVALID


def test_remove(tmp_path):
    path = tmp_path / "devices.json"
    store = PushStore(path, auth=AUTH, clock=Clock())
    store.upsert(DEV, _record())
    assert store.remove(DEV) is True
    assert store.remove(DEV) is False
    assert PushStore(path, auth=AUTH).get(DEV) is None


def test_garbage_file_is_an_empty_store(tmp_path):
    path = tmp_path / "devices.json"
    path.write_text("{not json")
    assert PushStore(path, auth=AUTH).active_devices() == {}
    path.write_text(json.dumps({"devices": {"bad id!": {}, DEV: {"relay": 3}, "dev-cccccccc": []}}))
    assert PushStore(path, auth=AUTH).active_devices() == {}


def test_store_path_respects_root_and_override(tmp_path, monkeypatch):
    monkeypatch.setenv("SPEECH2AGENT_ROOT", str(tmp_path / "root"))
    plain = Settings(_env_file=None, push_store_dir="")
    assert plain.push_store_path == tmp_path / "root" / "data" / "push" / "devices.json"
    custom = Settings(_env_file=None, push_store_dir=str(tmp_path / "elsewhere"))
    assert custom.push_store_path == tmp_path / "elsewhere" / "devices.json"


def test_defaults(monkeypatch):
    for key in (
        "PUSH_ENABLED",
        "PUSH_RELAY_ALLOWED_HOSTS",
        "PUSH_TIMEOUT",
        "PUSH_DEVICE_TTL_DAYS",
        "PUSH_ALLOW_INSECURE_RELAY",
    ):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    assert s.push_enabled is True
    assert s.push_relay_hosts == []
    assert s.push_timeout == 5.0
    assert s.push_device_ttl_days == 30
    assert s.push_allow_insecure_relay is False
    assert Settings(_env_file=None, push_relay_allowed_hosts=" A.example , b.example:8443 ").push_relay_hosts == [
        "a.example",
        "b.example:8443",
    ]
