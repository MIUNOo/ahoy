# SPDX-License-Identifier: AGPL-3.0-only
"""云端语音（火山）没配（2026-11-29）：网关照常起、照常干活，只是网关这边听不了也说不了。

守的几条：

- **启动**：两个凭据都空、或只填一个，``serve_forever`` 都不退出；日志说清楚缺哪个，从不带值；
- **一条火山连接都不开**：识别、合成、备用连接、持续通话，谁都不许握手（本文件里所有网络都被堵死，
  真有人去连就当场炸）；
- **手机本机识别 + 本机播报**的连接照旧端到端能用：字派出去、回话发 ``say``，一帧横幅都没有；
- **要用网关语音**的连接（送音频、开通话、要网关念）：收到 ``cloud_speech_unavailable`` 横幅，
  一条连接**只一次**，按连接的语言和平台说；文字照常到（``say_start`` 带着字）；
- 持续通话里不跑 VAD（喂了也开不出识别请求）。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from structlog.testing import capture_logs
from test_client_asr import _say
from test_client_tts import FakePhone
from test_hangup_redial import _asker
from test_session import _session
from test_session_call import QUIET, VOICE, FakeCallVad, _settle
from test_stale_report import Timeline, TimelineTransport, _until
from test_ws_server import FakeServerConn

from voice_gateway import asr as asr_mod
from voice_gateway import tts as tts_mod
from voice_gateway import ws_server
from voice_gateway.asr import AsrError, AsrHealth, AsrSession
from voice_gateway.config import Settings
from voice_gateway.transport import AudioIn, CallEnd, CallStart, TalkEnd, TalkStart, UtteranceStart
from voice_gateway.tts import TtsClient, TtsHealth, TtsNotConfigured
from voice_gateway.tts_cache import CachedTts
from voice_gateway.volc_protocol import Credentials
from voice_gateway.ws_server import ERROR_CODE_CLOUD_SPEECH, CloudSpeechNotice, WsConnection

EMPTY = Credentials("", "", "res")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """本文件里谁去连网络都算失败：火山的两个 websockets.connect、以及 asyncio 的底层建连。"""
    attempts: list[str] = []

    def refuse(*args, **kwargs):
        attempts.append(repr(args[:1]))
        raise AssertionError(f"不许连网络：{args[:1]!r}")

    async def refuse_async(*args, **kwargs):
        refuse(*args, **kwargs)

    monkeypatch.setattr(asr_mod.websockets, "connect", refuse)
    monkeypatch.setattr(tts_mod.websockets, "connect", refuse)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", refuse_async)
    return attempts


def _no_volc_settings(monkeypatch, app_id: str = "", token: str = "") -> None:
    monkeypatch.setattr(ws_server.settings, "volc_app_id", app_id)
    monkeypatch.setattr(ws_server.settings, "volc_access_token", token)


def _cloud_notices(fake: FakeServerConn) -> list[dict]:
    return [f for f in fake.text_frames if f.get("type") == "error" and f.get("code") == ERROR_CODE_CLOUD_SPEECH]


# ── 配置 ─────────────────────────────────────────────


class TestSettings:
    def _settings(self, app_id: str, token: str) -> Settings:
        return Settings(_env_file=None, volc_app_id=app_id, volc_access_token=token)

    def test_both_empty_is_not_configured(self):
        s = self._settings("", "")
        assert s.volc_configured is False
        assert s.volc_missing == ["VOLC_APP_ID", "VOLC_ACCESS_TOKEN"]

    @pytest.mark.parametrize(
        ("app_id", "token", "missing"),
        [("app", "", ["VOLC_ACCESS_TOKEN"]), ("", "tok", ["VOLC_APP_ID"]), ("app", "   ", ["VOLC_ACCESS_TOKEN"])],
    )
    def test_half_configured_counts_as_not_configured(self, app_id, token, missing):
        s = self._settings(app_id, token)
        assert s.volc_configured is False
        assert s.volc_missing == missing

    def test_both_set_is_configured(self):
        s = self._settings("app", "tok")
        assert s.volc_configured is True and s.volc_missing == []

    def test_credentials_know_they_are_empty(self):
        assert EMPTY.configured is False
        assert Credentials("app", "", "r").configured is False
        assert Credentials("app", "tok", "r").configured is True


# ── 启动 ─────────────────────────────────────────────


class _Stop(Exception):
    pass


class _FakeServe:
    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        raise _Stop

    async def __aexit__(self, *exc):
        return False


class _FakeDispatcher:
    async def run_forever(self):
        await asyncio.Future()


class _FakeLedger:
    def flush(self):
        pass


def _wire_serve(monkeypatch) -> None:
    monkeypatch.setattr(ws_server, "serve", _FakeServe)
    monkeypatch.setattr(ws_server, "event_hub", lambda: object())
    monkeypatch.setattr(ws_server, "app_dispatcher", lambda *_: _FakeDispatcher())
    monkeypatch.setattr(ws_server, "process_ledger", lambda: _FakeLedger())


class TestStartup:
    async def test_empty_keys_start_the_gateway(self, monkeypatch):
        _no_volc_settings(monkeypatch)
        _wire_serve(monkeypatch)
        with capture_logs() as logs:
            # 走到了 serve()（_FakeServe 一进门就抛 _Stop）= 没在凭据那一步 SystemExit。
            with pytest.raises(_Stop):
                await ws_server.serve_forever("127.0.0.1", 0)
        [line] = [e for e in logs if "云端语音关着" in e["event"]]
        assert line["log_level"] == "warning"
        assert line["缺"] == ["VOLC_APP_ID", "VOLC_ACCESS_TOKEN"]
        assert "手机本机" in line["event"]

    @pytest.mark.parametrize(
        ("app_id", "token", "missing"),
        [("app-SECRET-1", "", "VOLC_ACCESS_TOKEN"), ("", "tok-SECRET-2", "VOLC_APP_ID")],
    )
    async def test_partial_keys_start_and_name_the_missing_one(self, monkeypatch, app_id, token, missing):
        _no_volc_settings(monkeypatch, app_id, token)
        _wire_serve(monkeypatch)
        with capture_logs() as logs:
            with pytest.raises(_Stop):
                await ws_server.serve_forever("127.0.0.1", 0)
        [line] = [e for e in logs if "只填了一半" in e["event"]]
        assert line["log_level"] == "warning"
        assert missing in line["event"] and line["缺"] == [missing]
        assert "SECRET" not in repr(logs), "日志里带出了凭据的值"

    def test_configured_keys_say_so(self, monkeypatch):
        _no_volc_settings(monkeypatch, "app", "tok")
        with capture_logs() as logs:
            assert ws_server.log_cloud_speech_status() is True
        assert all(e["log_level"] != "warning" for e in logs)

    def test_status_frame_tells_the_console(self, monkeypatch):
        _no_volc_settings(monkeypatch, "app-SECRET", "")
        health = ws_server.gateway_health()
        assert health["cloud_speech"] == {"configured": False, "missing": ["VOLC_ACCESS_TOKEN"]}
        assert "SECRET" not in json.dumps(health, ensure_ascii=False)


# ── 识别 / 合成客户端自己守门 ──────────────────────────


class TestClientsRefuseToConnect:
    async def test_asr_never_handshakes(self, no_network):
        calls: list[int] = []

        async def on_unconfigured():
            calls.append(1)

        health = AsrHealth()
        async with AsrSession(
            EMPTY, connect_on_enter=False, pad_uplink=False, health=health, on_unconfigured=on_unconfigured
        ) as asr:
            assert asr.configured is False
            asr.prewarm("进入会话")
            asr.keep_warm = True
            await asr.begin_utterance()
            await asr.feed(VOICE * 20)
            await asr.end_utterance()
            await asr.begin_utterance()
            with pytest.raises(AsrError):
                await asr.connect()
        assert calls == [1, 1], "每次按下都告诉上层（一次性由 CloudSpeechNotice 管）"
        assert no_network == []
        assert health.state == "unknown", "没配不是「识别坏了」"

    async def test_asr_connect_on_enter_does_not_connect_either(self):
        # 电话那条路（connect_on_enter=True）进门就连：没配时 connect 当场拒，不握手。
        with pytest.raises(AsrError):
            async with AsrSession(EMPTY):
                pass

    async def test_tts_never_handshakes(self, no_network):
        health = TtsHealth()
        async with TtsClient(EMPTY, health=health) as tts:  # connect_on_enter 默认 True
            assert tts.configured is False
            with pytest.raises(TtsNotConfigured):
                async for _ in tts.synthesize("你好"):
                    pass
            with pytest.raises(TtsNotConfigured):
                await tts.connect()
        assert no_network == []
        assert health.state == "unknown" and not health.suspended(), "没配不记成永久错误"

    async def test_cache_hits_still_play_and_misses_hand_off_the_notice(self, tmp_path):
        messages: list[str] = []

        async def on_fatal(msg):
            messages.append(msg)

        cached = CachedTts(TtsClient(EMPTY), tmp_path, voice="v", speed_ratio=1.0, on_fatal=on_fatal)
        with pytest.raises(TtsNotConfigured):
            async for _ in cached.synthesize("有一条新汇报"):
                pass
        assert len(messages) == 1


# ── 横幅：一条连接一次 ─────────────────────────────────


class TestNotice:
    async def test_sent_once_in_the_connection_language(self):
        fake = FakeServerConn()
        conn = WsConnection(fake)
        notice = CloudSpeechNotice(conn)
        await notice()
        await notice("CachedTts 递过来的人话")
        await notice()
        [frame] = _cloud_notices(fake)
        assert "手机本机" in frame["message"] and "VOLC_APP_ID" in frame["message"]

    async def test_english_phone_and_mac_wording(self):
        fake = FakeServerConn()
        conn = WsConnection(fake)
        conn.lang = "en"
        await CloudSpeechNotice(conn)()
        [frame] = _cloud_notices(fake)
        assert frame["message"].startswith("Cloud speech (Volcano Engine) isn't set up")
        assert "On This Phone" in frame["message"]

        mac = FakeServerConn()
        mconn = WsConnection(mac)
        mconn.platform = "macos"
        await CloudSpeechNotice(mconn)()
        [frame] = _cloud_notices(mac)
        assert "Mac 版这边没有声音" in frame["message"]


# ── 会话端到端（真 AsrSession / TtsClient，空凭据）────────


class CountingVad(FakeCallVad):
    def __init__(self) -> None:
        super().__init__()
        self.fed = 0

    def feed(self, pcm):
        self.fed += 1
        return super().feed(pcm)


def _real_speech(notice):
    asr = AsrSession(EMPTY, connect_on_enter=False, pad_uplink=False, health=AsrHealth(), on_unconfigured=notice)
    tts = CachedTts(TtsClient(EMPTY, health=TtsHealth(), connect_on_enter=False), None, voice="v",
                    speed_ratio=1.0, on_fatal=notice)
    return asr, tts


class TestOnDevicePhone:
    async def test_text_only_session_works_end_to_end_without_volcengine(self, no_network):
        """iPhone 开了本机识别 + 本机播报：字派出去、回话走 ``say``，一帧横幅都没有。"""
        fake = FakeServerConn()
        conn_ws = WsConnection(fake)
        notice = CloudSpeechNotice(conn_ws)
        asr, tts = _real_speech(notice)
        tl = Timeline()
        conn = TimelineTransport(tl)
        phone = FakePhone(tl, conn)
        asked, responder = _asker("收到。")
        hooks = tl.hooks()
        hooks["on_say_abort"] = phone.on_say_abort
        s = _session(
            conn, asr=asr, tts=tts, vad=None, greeting="", responder=responder,
            ptt_endpoint_seconds=0.01, call_vad_factory=FakeCallVad, call_unmute_guard_ms=0,
            client_asr=True, client_tts=True, on_say=phone.on_say,
            server_asr=False, on_speech_unavailable=notice, **hooks,
        )
        run = asyncio.create_task(s.run())
        conn.push(TalkStart())
        conn.push(UtteranceStart("p1", ptt=True))
        _say(conn, "p1", "看一下", final="看一下磁盘。")
        conn.push(TalkEnd())
        await _until(lambda: asked)
        await _until(lambda: "收到。" in phone.texts())
        await _until(lambda: ("played", "收到。") in tl.items)
        # 持续通话也照常（手机识别，网关不跑 VAD 也不需要）。
        conn.push(CallStart(greet=True))
        await _until(lambda: "在呢，你说。" in phone.texts() or tl.phases())
        conn.push(CallEnd())
        await _settle(20)
        conn.close()
        await run
        assert asked == ["看一下磁盘。"]
        assert _cloud_notices(fake) == [], "本机语音的连接不该看到「云端语音没配」"
        assert no_network == []


class TestNeedsGatewaySpeech:
    async def test_push_to_talk_and_spoken_replies_get_one_notice(self, no_network):
        """老 iPhone / Mac：送音频、要网关念——不连火山，横幅只一次，文字照常到。"""
        fake = FakeServerConn()
        conn_ws = WsConnection(fake)
        notice = CloudSpeechNotice(conn_ws)
        asr, tts = _real_speech(notice)
        tl = Timeline()
        conn = TimelineTransport(tl)
        asked, responder = _asker("收到。")
        hooks = tl.hooks()
        hooks.pop("on_call_state")
        s = _session(
            conn, asr=asr, tts=tts, vad=None, greeting="", responder=responder,
            ptt_endpoint_seconds=0.01, server_asr=False, on_speech_unavailable=notice, **hooks,
        )
        run = asyncio.create_task(s.run())
        for _ in range(2):
            conn.push(TalkStart())
            for _ in range(10):
                conn.push(AudioIn(VOICE))
            conn.push(TalkEnd())
            await _settle(40)
        assert len(_cloud_notices(fake)) == 1, "按下说话送了音频：该提示（识别那一路）"
        await s.say("你好，我在")
        await s.say("有一条新汇报")
        await _settle(20)
        conn.close()
        await run
        assert len(_cloud_notices(fake)) == 1, "一条连接只提示一次"
        assert asked == [], "没识别，就没有可派的话"
        # 文字照常到 App：say_start 带着字，只是一帧音频都没有。
        assert ("say_start", "你好，我在") in tl.items and ("say_start", "有一条新汇报") in tl.items
        assert "frame" not in tl.kinds()
        assert no_network == []

    async def test_call_mode_skips_vad_and_notices_once(self, no_network):
        fake = FakeServerConn()
        conn_ws = WsConnection(fake)
        notice = CloudSpeechNotice(conn_ws)
        asr, tts = _real_speech(notice)
        tl = Timeline()
        conn = TimelineTransport(tl)
        vads: list[CountingVad] = []

        def vad_factory():
            vads.append(CountingVad())
            return vads[-1]

        s = _session(
            conn, asr=asr, tts=tts, vad=None, greeting="", ptt_endpoint_seconds=0.01,
            call_vad_factory=vad_factory, call_greeting="在呢，你说。", call_hangover_ms=100,
            call_preroll_ms=60, call_unmute_guard_ms=0, server_asr=False,
            on_speech_unavailable=notice, **tl.hooks(),
        )
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=True))
        await _settle(40)
        for pcm in [QUIET] * 5 + [VOICE] * 30 + [QUIET] * 20:
            conn.push(AudioIn(pcm))
        await _settle(80)
        conn.push(CallEnd())
        conn.push(CallStart(greet=False))
        await _settle(20)
        conn.push(CallEnd())
        await _settle(20)
        conn.close()
        await run
        assert vads and all(v.fed == 0 for v in vads), "云端识别没配还在跑 VAD"
        assert len(_cloud_notices(fake)) == 1
        assert no_network == []

    async def test_report_is_text_only_and_counts_as_delivered(self, no_network):
        """回拨接到一条没有本机播报的连接上：不念、不重念，文字到了就算送达。"""
        fake = FakeServerConn()
        notice = CloudSpeechNotice(WsConnection(fake))
        _, tts = _real_speech(notice)
        tl = Timeline()
        conn = TimelineTransport(tl)
        hooks = tl.hooks()
        hooks.pop("on_call_state")
        s = _session(conn, tts=tts, vad=None, greeting="", **hooks)
        run = asyncio.create_task(s.run())
        delivered: list[bool] = []

        async def after():
            delivered.append(True)

        await s.report("任务做完了。", after=after)
        conn.close()
        await run
        assert delivered == [True]
        assert ("say_start", "任务做完了。") in tl.items
        assert len(_cloud_notices(fake)) == 1


class TestRunSessionWiring:
    async def test_capabilities_frame_says_cloud_speech_is_off(self, monkeypatch):
        """run_session：没配时 capabilities 带 ``cloud_speech=false``；会话拿到的识别 / 合成都是
        「不连火山」的那种，横幅钩子接好了。用真的 AsrSession / TtsClient（空凭据）。"""
        from test_ws_server import FakeTasks

        _no_volc_settings(monkeypatch)
        made: dict = {}

        class FakeSession:
            client_asr = False
            client_tts = False
            call_active = False

            async def agent_state_changed(self):
                pass

            async def expect_report(self, task_id):
                pass

            def retract_progress(self, task_id, status):
                pass

            async def report(self, *a, **kw):
                pass

            async def say(self, text):
                pass

            async def run(self):
                await asyncio.sleep(0)

        def fake_make_session(conn, asr, tts, router, context, **kw):
            made.update(kw, asr=asr, tts=tts)
            return FakeSession()

        class FakeRouter:
            def __init__(self, *a, **kw):
                self.agent_session_id = None
                self.on_agent_session = None

            async def arm(self):
                pass

        class FakeHub:
            def __init__(self):
                self.clients = set()

            def add(self, client):
                self.clients.add(client)

            def discard(self, client):
                self.clients.discard(client)

        monkeypatch.setattr(ws_server, "TaskClient", lambda *a, **kw: FakeTasks([]))
        monkeypatch.setattr(ws_server, "event_hub", FakeHub)
        monkeypatch.setattr(ws_server, "DialogRouter", FakeRouter)
        monkeypatch.setattr(ws_server, "_make_session", fake_make_session)
        fake = FakeServerConn([json.dumps({"type": "hello", "platform": "macos"})])
        conn = WsConnection(fake)
        await conn.handshake("")
        await ws_server.run_session(conn)
        [caps] = [f for f in fake.text_frames if f["type"] == "capabilities"]
        assert caps["cloud_speech"] is False
        assert made["server_asr"] is False
        assert isinstance(made["on_speech_unavailable"], CloudSpeechNotice)
        assert made["asr"].configured is False
        assert _cloud_notices(fake) == [], "连上不提示：真用到语音时才说"
