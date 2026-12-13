# SPDX-License-Identifier: AGPL-3.0-only
"""英文一个都不能漏（2026-12-12）：网关这一半的守门测试。

1. **目录**：``i18n.MESSAGES`` 每一条都有英文，英文里没有汉字、全角标点、感叹号。
2. **源码**：``send_text("error" / "session_op" / …, message=<中文字面量>)`` 这种直接写在
   代码里的中文，必须是目录里某一条的中文原文（``localize`` 认得出来），不然英文连接上
   就会漏出一句中文。
3. **出口**：握手没过、会话出岔子、会话那一行的名字，在英文连接上没有汉字。
4. **Windows**：同一条目在 Windows 上不说「Mac」。
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

import voice_gateway
from voice_gateway import i18n, ws_server
from voice_gateway.i18n import (
    EFFORT_EN,
    EFFORT_ZH,
    MESSAGES,
    PROVIDER_NAMES_EN,
    UNDECLARED_LANG,
    localize,
    localize_session,
    t,
)
from voice_gateway.taskclient import TaskServerError
from voice_gateway.ws_server import AppClient, WsConnection, WsProtocolError, WsUnauthorized

from test_language import FakeTasks
from test_ws_server import FakeServerConn

SRC = Path(voice_gateway.__file__).parent
CJK = re.compile(r"[　-〿㐀-鿿＀-￯「」『』《》、。]")


def no_cjk(text: object) -> bool:
    return not CJK.search(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False))


class TestCatalogue:
    def test_every_entry_has_english_without_chinese(self):
        assert [key for key, entry in MESSAGES.items() if not entry.get("en")] == []
        dirty = [
            key for key, entry in MESSAGES.items()
            if not no_cjk(entry["en"]) or not no_cjk(entry.get("en_one", ""))
        ]
        assert dirty == []

    def test_english_has_no_exclamation_marks(self):
        assert [key for key, entry in MESSAGES.items() if "!" in entry["en"]] == []

    def test_spoken_english_has_no_symbols_a_voice_reads_badly(self):
        """念出来的那些（问候、按键提示、确认句）：不带省略号、箭头、斜杠。"""
        spoken = [
            key for key in MESSAGES
            if key.startswith(("confirm_", "help_", "hotkey", "repeat_", "choice", "plan_", "no_", "unclear"))
            or key in ("greeting", "call_greeting", "task_server_down", "hangup", "deciding", "report_done",
                       "uplink_silent", "echo_dropped", "internal_error", "lazy_key_failed", "waiting_notice",
                       "remaining", "nothing_said", "nothing_to_repeat", "auto_already_on", "mode_unknown")
        ]
        assert len(spoken) > 30
        assert [key for key in spoken if re.search(r"[…›/\\|<>]", MESSAGES[key]["en"])] == []

    def test_names_match_the_task_server(self):
        """两边各有一份表（两个包互不依赖）：对着查，别一边改了另一边没改。"""
        pytest.importorskip("task_server")
        from task_server import i18n as theirs

        assert EFFORT_EN == theirs.EFFORT_EN and EFFORT_ZH == theirs.EFFORT_ZH
        assert all(theirs.NAMES_EN[zh] == en for zh, en in PROVIDER_NAMES_EN.items())

    def test_plural(self):
        assert t("waiting_notice", "en", count=1, noun="approval") == "One task is waiting for your approval. "
        assert t("waiting_notice", "en", count=2, noun="decision") == "2 tasks are waiting for your decision. "

    def test_session_rows(self):
        row = {"id": "s1", "provider_name": "智谱 GLM", "effort": "xhigh", "effort_label": "极高"}
        assert localize_session(row, "en") == {
            "id": "s1", "provider_name": "Zhipu GLM", "effort": "xhigh", "effort_label": "Extra high",
        }
        assert localize_session(row, "zh") is row
        # 没选强度、显示的是那家默认档：只有中文名可认。
        assert localize_session({"effort": None, "effort_label": "高"}, "en")["effort_label"] == "High"
        # 用户自己起的接口名不动。
        assert localize_session({"provider_name": "我的转发"}, "en")["provider_name"] == "我的转发"


# ── 源码里直接写的中文 ───────────────────────────────


def _messages_written_in_code() -> list[tuple[str, int, str]]:
    """``send_text(…, message="中文")`` 和 ``_task_server_detail(exc) or "中文"`` 里的字面量。"""
    found = []
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name not in ("send_text", "send_notice"):
                continue
            for keyword in node.keywords:
                if keyword.arg != "message":
                    continue
                # ``t("键", lang, fields="…")`` 里的值是填进目录条目的，那一条本身有英文。
                inside_t = {
                    id(inner) for call in ast.walk(keyword.value)
                    if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "t"
                    for inner in ast.walk(call)
                }
                for child in ast.walk(keyword.value):
                    if id(child) in inside_t:
                        continue
                    if isinstance(child, ast.Constant) and isinstance(child.value, str) and CJK.search(child.value):
                        found.append((path.name, child.lineno, child.value))
        # ``message = _task_server_detail(exc) or "这个模型 / 强度用不了"``
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(getattr(target, "id", "") == "message" for target in node.targets):
                for child in ast.walk(node.value):
                    if isinstance(child, ast.Constant) and isinstance(child.value, str) and CJK.search(child.value):
                        found.append((path.name, child.lineno, child.value))
    return found


def test_chinese_written_in_code_is_in_the_catalogue():
    literals = _messages_written_in_code()
    assert len(literals) >= 10, len(literals)
    assert [f"{name}:{line}: {text}" for name, line, text in literals if not no_cjk(localize(text, "en"))] == []


def test_user_messages_of_speech_errors_are_in_the_catalogue():
    from voice_gateway import asr, tts, usage

    texts = [
        asr.user_message_for(None, "quota exceeded"), asr.user_message_for(45000001, "auth"),
        asr.user_message_for(55000000, "boom"),
        tts.TTS_QUOTA_MESSAGE, tts.TTS_AUTH_MESSAGE, tts.TtsNotConfigured().user_message,
    ]
    for name in dir(usage):
        value = getattr(usage, name)
        if isinstance(value, str) and CJK.search(value) and name.isupper():
            texts.append(value)
    assert len(texts) >= 6
    assert [text for text in texts if not no_cjk(localize(text, "en"))] == []
    assert localize(asr.user_message_for(55000000, "boom"), "en").startswith(
        "The speech recognition service reported error 55000000"
    )


# ── 出口 ─────────────────────────────────────────────


class TestHandshakeErrors:
    def test_undeclared_clients_get_english(self):
        assert UNDECLARED_LANG == "en"
        conn = WsConnection(FakeServerConn())
        for exc in (
            WsProtocolError("握手超时"), WsProtocolError("握手期间连接被关闭"), WsProtocolError("握手帧必须是文本"),
            WsProtocolError("握手帧不是合法 JSON"), WsProtocolError("期待 hello 帧，收到 'ping'"),
            WsUnauthorized("token 不匹配"),
        ):
            text = conn.handshake_error_text(exc)
            assert no_cjk(text) and text.endswith("."), text
        assert "pairing code" in conn.handshake_error_text(WsUnauthorized("token 不匹配"))

    async def test_a_chinese_client_with_a_wrong_token_still_gets_chinese(self):
        fake = FakeServerConn([json.dumps({"type": "hello", "token": "wrong", "lang": "zh"})])
        conn = WsConnection(fake)
        with pytest.raises(WsUnauthorized) as caught:
            await conn.handshake("secret")
        assert conn.lang_declared and conn.lang == "zh"
        assert conn.handshake_error_text(caught.value) == "token 不匹配"

    async def test_an_english_client_with_a_wrong_token_gets_english(self):
        fake = FakeServerConn([json.dumps({"type": "hello", "token": "wrong", "lang": "en-GB"})])
        conn = WsConnection(fake)
        with pytest.raises(WsUnauthorized) as caught:
            await conn.handshake("secret")
        assert conn.lang == "en"
        assert conn.handshake_error_text(caught.value) == t("handshake_bad_token", "en")

    async def test_a_wrong_token_learns_nothing_else(self):
        """语言是在 token 之前读的；别的（设备、协议版本）照旧在 token 之后。"""
        fake = FakeServerConn([json.dumps({"type": "hello", "token": "wrong", "lang": "en", "device_id": "d" * 32,
                                           "platform": "ios", "app": {"protocol": 0}})])
        conn = WsConnection(fake)
        with pytest.raises(WsUnauthorized):
            await conn.handshake("secret")
        assert conn.device_id is None and conn.app is None and conn.platform is None


class TestEnglishConnection:
    async def _client(self, lang="en"):
        fake = FakeServerConn()
        conn = WsConnection(fake)
        conn.lang = lang
        return fake, AppClient(conn, FakeTasks())

    async def test_incomplete_frames_and_failed_requests(self):
        fake, client = await self._client()
        await client._permission({"type": "permission"})
        await client._answer({"type": "answer"})
        frames = fake.text_frames
        assert len(frames) == 2 and all(no_cjk(frame["message"]) for frame in frames)

    async def test_the_same_in_chinese_is_unchanged(self):
        fake, client = await self._client("zh")
        await client._permission({"type": "permission"})
        assert fake.text_frames[0]["message"] == "permission 帧缺 request_id 或 decision"

    async def test_session_rows_are_localized_on_the_way_out(self):
        fake, client = await self._client()
        row = {"id": "s1", "provider": "glm", "provider_name": "智谱 GLM", "effort": "high", "effort_label": "高"}
        await client._conn.send_text("session_event", session=row)
        await client._conn.send_text("session_list", sessions=[row, dict(row, provider_name="通义千问")])
        event, listing = fake.text_frames
        assert event["session"]["provider_name"] == "Zhipu GLM" and event["session"]["effort_label"] == "High"
        assert [s["provider_name"] for s in listing["sessions"]] == ["Zhipu GLM", "Qwen"]
        assert no_cjk(fake.text_frames)
        assert row["provider_name"] == "智谱 GLM"   # 原件没被改：别的连接还要用

    async def test_chinese_connections_get_the_rows_untouched(self):
        fake, client = await self._client("zh")
        row = {"id": "s1", "provider_name": "智谱 GLM", "effort": "high", "effort_label": "高"}
        await client._conn.send_text("session_event", session=row)
        assert fake.text_frames[0]["session"] == row

    async def test_raw_task_server_errors_are_not_shown_in_english(self):
        fake, client = await self._client()

        class Failing(FakeTasks):
            async def decide_permission(self, *args, **kwargs):
                raise TaskServerError("POST /permissions/x 返回 500：boom")

        client._tasks = Failing()
        await client.handle_control({"type": "permission", "request_id": "r1", "decision": "allow"})
        assert fake.text_frames[-1]["message"] == t("request_failed", "en")

    def test_crash_and_list_failure_do_not_quote_the_exception(self):
        assert no_cjk(t("session_crashed", "en", error="连接 ASR 失败：401"))
        assert "401" not in t("session_crashed", "en", error="连接 ASR 失败：401")
        assert t("session_crashed", "zh", error="x") == "会话异常：x"
        assert no_cjk(t("session_list_failed", "en", error="GET /sessions 失败：x"))


class TestWindowsWording:
    def test_no_entry_says_mac_on_windows(self, monkeypatch):
        monkeypatch.setattr(i18n, "WINDOWS", True)
        said = {}
        for key, entry in MESSAGES.items():
            # Mac 版 App 自己的那一条：只有 Mac 版会收到。
            if key.endswith("_windows") or key == "cloud_speech_off_mac":
                continue
            fields = {name: 2 for name in re.findall(r"{(\w+)}", entry["en"] + entry["zh"])}
            for lang in ("en", "zh"):
                said[(key, lang)] = t(key, lang, **fields)
        assert [key for key, text in said.items() if "Mac" in text] == []
        assert t("task_server_no_reply", "en") == "The task service on the computer isn't responding. Try again in a moment."
        assert t("task_server_no_reply", "zh") == "电脑上的任务服务没响应，稍后再试"
        assert "Ahoy window" in t("interrupt_needs_restart", "en")
        # 代码里写死的中文固定句，发出去之前也换。
        assert localize("Mac 上的任务服务没响应，稍后再试", "zh") == "电脑上的任务服务没响应，稍后再试"
        assert localize("Mac 上的任务服务没响应，稍后再试", "en") == t("task_server_no_reply", "en")

    def test_macos_is_unchanged(self, monkeypatch):
        monkeypatch.setattr(i18n, "WINDOWS", False)
        assert localize("Mac 上的任务服务没响应，稍后再试", "zh") == "Mac 上的任务服务没响应，稍后再试"
        assert "Mac" in t("task_server_no_reply", "en")
        assert ws_server.UNDECLARED_LANG == "en"
