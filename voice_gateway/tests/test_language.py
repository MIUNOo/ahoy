# SPDX-License-Identifier: AGPL-3.0-only
"""英文支持的协议面（2026-11-28，docs/2026-11-28-英文支持.md）。

- ``hello.lang`` / ``set_language`` → 连接的语言，回 ``language``；
- 不报语言的老 App：一帧不多、一个字不变（中文）；
- 英文连接：横幅里网关自己的中文固定句换成英文、TaskClient 带请求头；
- 目录本身：每条都有英文、占位符两边对得上、散落在各模块里的中文常量和目录一致
  （``localize`` 靠逐字相等认句子，差一个标点英文连接就会冒出中文）。
"""

from __future__ import annotations

import json
import string

import httpx
import pytest

from voice_gateway import i18n
from voice_gateway.i18n import MESSAGES, localize, normalize_lang, t
from voice_gateway.ws_server import (
    CONTROL_TYPES,
    ERROR_CODE_LANG_SPEECH,
    GATEWAY_CAPABILITIES,
    AppClient,
    WsConnection,
    WsTransport,
    agent_image_cue,
    report_unspoken_message,
)
from voice_gateway.taskclient import PendingAnnouncement, TaskClient

from test_ws_server import FakeServerConn, FakeTasks


def _hello(**fields) -> str:
    return json.dumps({"type": "hello", **fields})


class TestNormalize:
    @pytest.mark.parametrize("raw", ["en", "EN", "en-US", "en_GB", " en "])
    def test_english_spellings(self, raw):
        assert normalize_lang(raw) == "en"

    @pytest.mark.parametrize("raw", [None, "", "zh", "zh-CN", "fr", 3, "english"])
    def test_everything_else_is_chinese(self, raw):
        assert normalize_lang(raw) == "zh"


ENGLISH_SAYS_LESS = {"session_list_failed", "handshake_not_hello", "session_crashed", "frame_incomplete"}


class TestCatalog:
    def test_every_entry_has_english(self):
        missing = [key for key, entry in MESSAGES.items() if not entry.get("en")]
        assert missing == []

    def test_placeholders_match(self):
        """中英两边的 {占位符} 一样：少一个 format 就 KeyError，多一个就念出花括号。"""
        fmt = string.Formatter()
        for key, entry in MESSAGES.items():
            zh = {name for _, name, _, _ in fmt.parse(entry["zh"]) if name}
            en = {name for _, name, _, _ in fmt.parse(entry["en"]) if name}
            if key == "waiting_notice":
                # 英文不用「有 / 另外有」那个 lead。
                zh.discard("lead")
            if key in ENGLISH_SAYS_LESS:
                # 英文不把给开发者看的原文（异常、帧名、字段名）拿给用户看。
                assert en <= zh, key
                continue
            assert zh == en, key
            one = {name for _, name, _, _ in fmt.parse(entry.get("en_one", "")) if name}
            assert one <= en, key

    def test_scattered_chinese_constants_match_the_catalog(self):
        """这些常量没改成从目录取（老测试按原文断言），但必须和目录逐字相同。"""
        from voice_gateway import asr, tts, usage

        assert usage.ASR_CAP_MESSAGE == t("asr_cap")
        assert usage.TTS_CAP_MESSAGE == t("tts_cap")
        assert tts.TTS_QUOTA_MESSAGE == t("tts_quota")
        assert tts.TTS_AUTH_MESSAGE == t("tts_auth")
        assert asr.user_message_for(None, "quota exceeded") == t("asr_quota")
        assert asr.user_message_for(45000001, "") == t("asr_auth")

    def test_localize(self):
        assert localize("汇报完毕。", "en") == "End of report."
        assert localize("汇报完毕。", "zh") == "汇报完毕。"
        assert localize("模型自己说的一句话", "en") == "模型自己说的一句话"
        assert localize("Already English.", "en") == "Already English."

    def test_greetings(self):
        from voice_gateway.__main__ import DEFAULT_GREETING
        from voice_gateway.tts_cache import CALL_GREETING

        assert localize(DEFAULT_GREETING, "en") == "Hi, I'm here. What can I do for you?"
        assert localize(CALL_GREETING, "en") == "I'm here, go ahead."


class TestHandshake:
    async def test_hello_lang_en(self):
        conn = WsConnection(FakeServerConn([_hello(lang="en")]))
        await conn.handshake("")
        assert conn.lang == "en" and conn.lang_declared

    async def test_old_hello_is_chinese_and_undeclared(self):
        conn = WsConnection(FakeServerConn([_hello()]))
        await conn.handshake("")
        assert conn.lang == "zh" and not conn.lang_declared

    async def test_unknown_lang_falls_back_to_chinese(self):
        conn = WsConnection(FakeServerConn([_hello(lang="fr")]))
        await conn.handshake("")
        assert conn.lang == "zh" and conn.lang_declared

    def test_capability_is_advertised(self):
        assert "lang_en" in GATEWAY_CAPABILITIES


class TestSetLanguage:
    def test_is_a_control_frame(self):
        assert "set_language" in CONTROL_TYPES

    async def test_read_loop_hands_it_to_the_control_plane(self):
        seen: list[dict] = []

        async def on_control(msg):
            seen.append(msg)

        fake = FakeServerConn([json.dumps({"type": "set_language", "lang": "en"})])
        events = [e async for e in WsTransport(WsConnection(fake), on_control).events()]
        assert events == []
        assert seen == [{"type": "set_language", "lang": "en"}]

    async def test_switching_to_english_answers_and_warns_about_volcano(self):
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), FakeTasks())
        await client.handle_control({"type": "set_language", "lang": "en"})
        frames = fake.text_frames
        assert frames[0] == {"type": "language", "lang": "en", "client_speech_required": True}
        assert frames[1]["type"] == "error"
        assert frames[1]["code"] == ERROR_CODE_LANG_SPEECH
        assert "on-device" in frames[1]["message"]

    async def test_english_with_phone_speech_needs_no_warning(self):
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), FakeTasks())
        client._conn.lang = "en"
        await client.send_language(client_speech=True)
        assert [f["type"] for f in fake.text_frames] == ["language"]

    async def test_switching_back_to_chinese(self):
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), FakeTasks())
        await client.handle_control({"type": "set_language", "lang": "en"})
        fake.sent.clear()
        await client.handle_control({"type": "set_language", "lang": "zh"})
        assert fake.text_frames == [{"type": "language", "lang": "zh", "client_speech_required": False}]
        assert client.lang == "zh"

    async def test_on_language_hook_does_the_switch(self):
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), FakeTasks())
        got: list[str] = []

        async def hook(lang):
            got.append(lang)

        client.on_language = hook
        await client.handle_control({"type": "set_language", "lang": "en-US"})
        assert got == ["en"]
        assert fake.text_frames == []  # 回帧由 hook（run_session）负责


class TestBannersFollowTheConnection:
    async def test_fixed_chinese_message_becomes_english(self):
        fake = FakeServerConn()
        conn = WsConnection(fake)
        conn.lang = "en"
        await conn.send_text("session_op", op="pin", session_id="", ok=False, message="没有指明是哪个会话")
        assert fake.text_frames[0]["message"] == t("no_session_named", "en")
        assert "which session" in fake.text_frames[0]["message"]

    async def test_chinese_connection_is_untouched(self):
        fake = FakeServerConn()
        await WsConnection(fake).send_text("error", message="没有指明是哪个会话")
        assert fake.sent == ['{"type": "error", "message": "没有指明是哪个会话"}']

    def test_report_unspoken(self):
        item = PendingAnnouncement(task_id="t", status="done", announcement="", instruction="")
        assert report_unspoken_message(item, "en") == (
            "A report couldn't be read aloud: a task. You can read it in the session in the app."
        )
        assert report_unspoken_message(item) == "有一条汇报没念出来：一个任务。文字在 App 的会话记录里能看到。"

    def test_agent_image_cue(self):
        assert agent_image_cue(1, "en") == "The agent sent you an image."
        assert agent_image_cue(3, "en") == "The agent sent you 3 images."
        assert agent_image_cue(2) == "发来两张图"


class TestTaskClientHeader:
    def _client(self, seen: list[httpx.Request]) -> TaskClient:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"spoken": "ok", "task_id": "t1", "status": "queued"})

        client = TaskClient("http://task-server")
        client._http = httpx.AsyncClient(
            base_url="http://task-server", transport=httpx.MockTransport(handler)
        )
        return client

    async def test_english_sends_the_header_and_stores_lang_on_the_task(self):
        seen: list[httpx.Request] = []
        client = self._client(seen)
        client.lang = "en"
        await client.dispatch("Fix the tests", "app", "s1")
        await client.status()
        assert all(r.headers.get("X-Speech-Lang") == "en" for r in seen)
        assert json.loads(seen[0].content)["lang"] == "en"

    async def test_chinese_requests_are_unchanged(self):
        seen: list[httpx.Request] = []
        client = self._client(seen)
        await client.dispatch("修测试", "app", "s1")
        await client.status()
        assert all("X-Speech-Lang" not in r.headers for r in seen)
        assert "lang" not in json.loads(seen[0].content)

    def test_announcement_carries_the_task_language(self):
        row = {"id": "t", "status": "done", "announcement": "Done.", "lang": "en"}
        assert TaskClient._to_announcement(row).lang == "en"
        assert TaskClient._to_announcement({"id": "t", "status": "done"}).lang == "zh"


class TestBark:
    def test_english_task_gets_an_english_notification(self):
        from voice_gateway.notifier import BarkNotifier

        bark = BarkNotifier("http://bark.local", "k1")
        item = PendingAnnouncement(
            task_id="t", status="needs_confirm", announcement="", instruction="x", lang="en"
        )
        payload = bark.payload(item)
        assert payload["title"] == "Needs your approval"
        assert payload["body"] == "A task has a result.\nTap to hear the report"

    def test_chinese_notification_unchanged(self):
        from voice_gateway.notifier import BarkNotifier

        bark = BarkNotifier("http://bark.local", "k1")
        item = PendingAnnouncement(task_id="t", status="done", announcement="", instruction="x")
        payload = bark.payload(item)
        assert payload["title"] == "任务完成"
        assert payload["body"] == "有个任务有结果了。\n点开听播报"


class TestSessionSpeaksTheConnectionLanguage:
    """网关自己的固定句在 ``_say_locked`` 那一处按连接的语言换：问候、确认、按键回话。"""

    async def test_fixed_phrases_are_spoken_in_english(self):
        from test_session import FakeTransport, FakeTts, _session
        from voice_gateway.__main__ import DEFAULT_GREETING
        from voice_gateway.dialog import DECISION_CONFIRM_ALLOW

        started: list[str] = []

        async def on_say_start(text: str) -> None:
            started.append(text)

        tts = FakeTts()
        session = _session(FakeTransport(), tts=tts, greeting="", on_say_start=on_say_start)
        session.lang = "en"
        await session.say(DEFAULT_GREETING)
        await session.say(DECISION_CONFIRM_ALLOW)
        await session.say("Done: all 12 tests pass.")
        assert tts.spoken == [
            "Hi, I'm here. What can I do for you?",
            "OK, approved. Carrying on.",
            "Done: all 12 tests pass.",
        ]
        assert started == tts.spoken  # 字幕和声音是同一句

    async def test_chinese_session_is_untouched(self):
        from test_session import FakeTransport, FakeTts, _session
        from voice_gateway.__main__ import DEFAULT_GREETING

        tts = FakeTts()
        session = _session(FakeTransport(), tts=tts, greeting="")
        assert session.lang == i18n.DEFAULT_LANG == "zh"
        await session.say(DEFAULT_GREETING)
        assert tts.spoken == [DEFAULT_GREETING]
