# SPDX-License-Identifier: AGPL-3.0-only
"""手机本机播报（2026-10-21）：网关只送字（``say``），手机合成、播放，用 ``say_ack`` 报念完。

守的几条：

- **一句火山 TTS 都不合成、一帧下行音频都不推**；网关账本的合成字数是 0，手机直连云端
  花的字另记一个数；
- 网关的播报逻辑一行不换：话筒优先级和让位、过时撤回（``say_abort`` 带上手机那句的编号）、
  汇报被打断排回去从头念、按 0 / 按 3、1/2/5 当场处理、挂断即停；
- 「念完」以手机的 ``say_ack done`` 为准：之前门关着（半双工），之后才算回声保护期；
- 回声兜底照样拿「让手机念的那句字」去比；
- 协商：``hello.tts = client`` → 网关报 ``client_tts`` 能力、回 ``tts_mode``；手机切回
  ``server`` 就回到火山合成、推音频。老客户端不受影响。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from structlog.testing import capture_logs
from test_client_asr import SpyAsr, _say
from test_hangup_redial import _asker
from test_progress_repeat import DONE, QUIET_TIMEOUT, REQUEST, Rig, _running
from test_session import FakeTts, _ctx, _session
from test_session_call import FakeCallVad, _settle
from test_speech_priority import _request, _script, _with_auto
from test_stale_report import Timeline, TimelineTransport, _until
from test_ws_server import FakeServerConn, _drain, _hello

from voice_gateway import ws_server
from voice_gateway.audio import PlaybackResult
from voice_gateway.client_speech import ClientSpeechPlayer, done_deadline_seconds, looks_truncated
from voice_gateway.dialog import render_announcement
from voice_gateway.taskclient import PendingAnnouncement
from voice_gateway.dialog import DECISION_CONFIRM_ALLOW, DECISION_CONFIRM_AUTO
from voice_gateway.latency import SpeechLatencyBook
from voice_gateway.notifier import ReportYielded
from voice_gateway.session import ReportTopic
from voice_gateway.transport import (
    CallEnd,
    CallStart,
    SayAck,
    TalkStart,
    TtsMode,
    UtteranceStart,
)
from voice_gateway.tts import TtsClient
from voice_gateway.usage import UsageLedger
from voice_gateway.volc_protocol import Credentials
from voice_gateway.ws_server import CLIENT_TTS, GATEWAY_CAPABILITIES, WsConnection

LONG = "任务做完了：一共改了三个文件，测试全部通过，新加了二十条用例，要我提交吗？" * 2


class FakePhone:
    """手机那头：收到 ``say`` 就开念（``started``）、按字数播一会儿、播完回 ``done``。

    ``mode``：``auto``（照常念）/ ``silent``（一个 ack 都不回）/ ``fail``（回 ``failed``）/
    ``start_only``（只回 ``started``，永远不回 ``done``）。
    """

    def __init__(
        self,
        tl: Timeline,
        conn,
        *,
        ms_per_char: float = 0.5,
        mode: str = "auto",
        provider: str = "system",
        cloud_chars: bool = False,
    ) -> None:
        self.tl = tl
        self.conn = conn
        self.ms_per_char = ms_per_char
        self.mode = mode
        self.provider = provider
        self.cloud_chars = cloud_chars
        self.says: list[dict] = []
        self.aborts: list[tuple[str, str | None]] = []
        self.playing: dict[str, asyncio.Task] = {}

    def texts(self) -> list[str]:
        return [frame["text"] for frame in self.says]

    async def on_say(self, frame: dict) -> None:
        self.says.append(frame)
        self.tl.items.append(("say", frame["text"]))
        if self.mode == "silent":
            return
        self.playing[frame["speech_id"]] = asyncio.create_task(self._play(frame))

    async def _play(self, frame: dict) -> None:
        sid, text = frame["speech_id"], frame["text"]
        await asyncio.sleep(0.001)
        if self.mode == "fail":
            self.conn.push(SayAck(sid, "failed", reason="没有中文语音"))
            return
        fallback = "火山直连超时" if self.provider == "system" and self.cloud_chars else None
        self.conn.push(SayAck(sid, "started", provider=self.provider, first_audio_ms=37, fallback=fallback))
        if self.mode == "start_only":
            return
        await asyncio.sleep(len(text) * self.ms_per_char / 1000)
        self.playing.pop(sid, None)
        self.tl.items.append(("played", text))
        chars = len(text) if self.cloud_chars and self.provider == "volcano" else 0
        self.conn.push(SayAck(sid, "done", provider=self.provider, played_ms=len(text) * 200, cloud_chars=chars))

    async def on_say_abort(self, reason: str, *, speech_id: str | None = None) -> None:
        self.tl.items.append(("say_abort", reason))
        self.aborts.append((reason, speech_id))
        task = self.playing.pop(speech_id, None) if speech_id else None
        if task is not None:
            task.cancel()
            self.conn.push(SayAck(speech_id, "aborted", played_ms=10, reason=reason))


def _phone_session(tl: Timeline, *, phone_kw=None, tts=None, **kw):
    conn = TimelineTransport(tl)
    phone = FakePhone(tl, conn, **(phone_kw or {}))
    modes: list[bool] = []

    async def on_mode(client):
        modes.append(client)

    hooks = tl.hooks()
    hooks["on_say_abort"] = phone.on_say_abort
    if "on_call_state" in kw:
        hooks.pop("on_call_state")
    s = _session(
        conn,
        asr=SpyAsr(),
        tts=tts if tts is not None else FakeTts(frames_per_call=4),
        vad=None,
        greeting="",
        ptt_endpoint_seconds=0.01,
        call_vad_factory=FakeCallVad,
        call_greeting="在呢，你说。",
        call_hangover_ms=100,
        call_preroll_ms=60,
        call_unmute_guard_ms=0,
        client_tts=True,
        on_say=phone.on_say,
        on_tts_mode=on_mode,
        **hooks,
        **kw,
    )
    s.player._frame_ms = 1
    return s, conn, phone, modes


def _frames(tl: Timeline) -> int:
    return tl.kinds().count("frame")


# ── 帧与协商 ─────────────────────────────────────────


class TestFrames:
    async def test_tts_mode_and_say_ack_frames_become_events(self):
        fake = FakeServerConn(
            [
                json.dumps({"type": "tts_mode", "mode": "client"}),
                json.dumps(
                    {
                        "type": "say_ack",
                        "speech_id": "s1",
                        "event": "started",
                        "provider": "volcano",
                        "first_audio_ms": 412,
                        "fallback": None,
                    }
                ),
                json.dumps(
                    {
                        "type": "say_ack",
                        "speech_id": "s1",
                        "event": "done",
                        "played_ms": 2300,
                        "cloud_chars": 14,
                    }
                ),
                json.dumps({"type": "tts_mode", "mode": "server"}),
            ]
        )
        assert await _drain(fake) == [
            TtsMode(client=True),
            SayAck("s1", "started", provider="volcano", first_audio_ms=412),
            SayAck("s1", "done", played_ms=2300, cloud_chars=14),
            TtsMode(client=False),
        ]

    async def test_malformed_frames_are_ignored(self):
        fake = FakeServerConn(
            [
                json.dumps({"type": "tts_mode", "mode": "phone"}),
                json.dumps({"type": "say_ack", "event": "done"}),
                json.dumps({"type": "say_ack", "speech_id": "s1", "event": "exploded"}),
                json.dumps({"type": "say_ack", "speech_id": 3, "event": "done"}),
            ]
        )
        assert await _drain(fake) == []

    async def test_bad_numbers_and_unknown_providers_are_dropped(self):
        fake = FakeServerConn(
            [
                json.dumps(
                    {
                        "type": "say_ack",
                        "speech_id": "s2",
                        "event": "done",
                        "provider": "evil",
                        "played_ms": -5,
                        "cloud_chars": "many",
                        "reason": "x" * 500,
                    }
                ),
            ]
        )
        [ack] = await _drain(fake)
        assert ack.provider is None and ack.played_ms is None and ack.cloud_chars == 0
        assert ack.reason is not None and len(ack.reason) == 200

    async def test_hello_can_ask_for_client_tts(self):
        conn = WsConnection(FakeServerConn([json.dumps({"type": "hello", "tts": "client"})]))
        await conn.handshake("")
        assert conn.client_tts is True
        old = WsConnection(FakeServerConn([_hello()]))
        await old.handshake("")
        assert old.client_tts is False, "老客户端不带 tts：照旧收下行音频"

    def test_capability_is_advertised(self):
        assert CLIENT_TTS == "client_tts"
        assert CLIENT_TTS in GATEWAY_CAPABILITIES
        assert CLIENT_TTS in ws_server.gateway_health()["capabilities"]

    def test_the_protocol_table_lists_the_frames(self):
        doc = ws_server.__doc__ or ""
        for frame in ("``tts_mode {mode}``", "``say_ack {speech_id", "``say {speech_id", "speech_id?}``"):
            assert frame in doc, frame

    async def test_notifiers_speak_the_wire_format(self):
        fake = FakeServerConn()
        conn = WsConnection(fake)
        on_mode, on_say, on_usage = ws_server._client_tts_notifiers(conn, None)
        await on_mode(True)
        await on_say({"speech_id": "s1", "text": "在呢", "priority": 4, "kind": "reply", "fixed": True})
        abort = ws_server._say_abort_notifier(conn)
        await abort("让位给更要紧的话", speech_id="s1")
        await abort("重听，从头念")
        on_usage(5, "volcano")  # 没有账本也不炸
        assert fake.text_frames == [
            {"type": "tts_mode", "mode": "client"},
            {"type": "say", "speech_id": "s1", "text": "在呢", "priority": 4, "kind": "reply", "fixed": True},
            {"type": "say_abort", "reason": "让位给更要紧的话", "speech_id": "s1"},
            {"type": "say_abort", "reason": "重听，从头念"},
        ]

    async def test_the_session_built_for_a_client_tts_connection_starts_in_client_mode(self):
        conn = WsConnection(FakeServerConn([json.dumps({"type": "hello", "tts": "client"})]))
        await conn.handshake("")

        async def responder(text):
            return None

        responder.handle_dtmf = lambda digit: None  # type: ignore[attr-defined]
        session = ws_server._make_session(conn, SpyAsr(), FakeTts(), responder, _ctx())
        assert session.client_tts is True
        legacy = WsConnection(FakeServerConn([_hello()]))
        await legacy.handshake("")
        assert ws_server._make_session(legacy, SpyAsr(), FakeTts(), responder, _ctx()).client_tts is False

    async def test_a_client_tts_connection_does_not_open_a_volc_tts_connection(self):
        """``connect_on_enter=False``：进 ``async with`` 不握手（这里连不上网也不会炸）。"""
        creds = Credentials(app_id="app", access_token="not-a-real-token", resource_id="seed-tts-2.0")
        async with TtsClient(creds, connect_on_enter=False) as client:
            assert client.is_connected is False

    def test_sip_sessions_never_go_client(self):
        """有 VAD（SIP 那条路）或者没接 on_say：client_tts 传了也不认。"""
        tl = Timeline()
        s = _session(TimelineTransport(tl), client_tts=True)
        assert s.client_tts is False


# ── 一句话：say 替掉下行音频 ─────────────────────────────


class TestSay:
    async def test_say_replaces_audio_and_volc_is_never_called(self):
        tl = Timeline()
        tts = FakeTts(frames_per_call=4)
        s, conn, phone, _ = _phone_session(tl, tts=tts)
        run = asyncio.create_task(s.run())
        await s.say("你好，我在。有什么要我做的？")
        assert tts.spoken == [], "一句火山 TTS 都不合成"
        assert _frames(tl) == 0, "一帧下行音频都不推"
        assert phone.texts() == ["你好，我在。有什么要我做的？"]
        frame = phone.says[0]
        assert frame["priority"] == 4 and frame["kind"] == "reply"
        assert frame["fixed"] is True, "问候语是固定句：手机可以缓存云端音频"
        assert frame["speech_id"].startswith("s")
        # say_start → say → 手机播完 → say_end
        assert tl.kinds() == ["say_start", "say", "played", "say_end"]
        conn.close()
        await run

    async def test_say_end_waits_for_the_phone_to_finish_playing(self):
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"mode": "start_only"})
        run = asyncio.create_task(s.run())
        saying = asyncio.create_task(s.say(LONG))
        await _until(lambda: phone.says)
        await _settle(20)
        assert "say_end" not in tl.kinds(), "手机还没回 done：这句还在念"
        assert s._speaking.locked() and s._playing_now()
        sid = phone.says[0]["speech_id"]
        conn.push(SayAck(sid, "done", played_ms=4000))
        await asyncio.wait_for(saying, 1)
        assert tl.kinds()[-1] == "say_end"
        assert not s._playing_now()
        conn.close()
        await run

    async def test_a_report_settles_only_after_the_phone_is_done(self):
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl)
        run = asyncio.create_task(s.run())
        marked: list[int] = []

        async def mark():
            marked.append(1)

        ok = await s.report(DONE, mark, topic=ReportTopic("t1", "done", "s1"))
        assert ok is True and marked == [1]
        frame = phone.says[0]
        assert frame["kind"] == "report" and frame["priority"] == 2
        assert frame["topic"] == {"task_id": "t1", "status": "done", "kind": "report"}
        assert frame["fixed"] is False
        conn.close()
        await run

    async def test_phone_failure_keeps_the_report_for_a_retry(self):
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"mode": "fail"})
        run = asyncio.create_task(s.run())
        marked: list[int] = []

        async def mark():
            marked.append(1)

        ok = await s.report(DONE, mark, topic=ReportTopic("t1", "done", "s1"))
        assert ok is False and marked == [], "手机没念出来 = 合成失败：不销账，留着重念"
        conn.close()
        await run

    async def test_no_ack_at_all_is_a_failure_not_a_hang(self):
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"mode": "silent"})
        s._client_speech._start_timeout = 0.05
        run = asyncio.create_task(s.run())
        marked: list[int] = []

        async def mark():
            marked.append(1)

        ok = await asyncio.wait_for(s.report(DONE, mark), 2)
        assert ok is False and marked == []
        assert not s._speaking.locked(), "话筒放出来了"
        conn.close()
        await run

    async def test_started_but_never_done_counts_as_said_after_the_deadline(self):
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"mode": "start_only"})
        s._client_speech._done_deadline = lambda text: 0.05
        run = asyncio.create_task(s.run())
        with capture_logs() as logs:
            ok = await asyncio.wait_for(s.report(DONE, None), 2)
        assert ok is True
        assert any("一直没回念完" in e["event"] for e in logs)
        conn.close()
        await run

    def test_done_deadline_grows_with_the_text(self):
        assert done_deadline_seconds("好") < done_deadline_seconds(LONG)
        assert done_deadline_seconds(LONG) > len(LONG) * 0.3

    async def test_a_long_report_reaches_the_phone_whole_with_its_closing(self):
        """2026-12-06：长汇报没有结尾。网关这头一个字不少：稿子（过了上限、补了「后面还有」再补
        「汇报完毕」）原样整段交给手机，手机回「念完」就销账。结尾丢在手机合成那一步。"""
        body = "我把网关的推送模块看了一遍，登记、中继和响铃三段都通了，测试也全部通过。" * 28
        # task-server `reply_to_speech` 超了 1000 字的样子：停在句末，补一句「后面还有，看屏幕吧。」
        announcement = f"{body[:990]} 后面还有，看屏幕吧。"
        item = PendingAnnouncement(
            task_id="t1", agent_session_id="s1", status="done", announcement=announcement, instruction="x"
        )
        script = render_announcement(item)
        assert len(script) > 1000
        assert script.endswith("后面还有，看屏幕吧。 汇报完毕。")
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"ms_per_char": 0.01})
        run = asyncio.create_task(s.run())
        ok = await s.report(script, None, topic=ReportTopic("t1", "done", "s1"))
        assert ok is True
        assert phone.texts() == [script], "整段一个 say，结尾在里面"
        conn.close()
        await run

    async def test_a_done_that_is_far_too_short_for_its_text_is_flagged(self):
        """手机说念完了、音频却比字数短得多（真机：335 字 32.6 秒、298 字 12.7 秒）：打一行警告，
        只有字数和毫秒，不带稿子。"""
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"mode": "start_only"})
        run = asyncio.create_task(s.run())
        text = "测试全部通过。" * 43  # 301 字
        with capture_logs() as logs:
            saying = asyncio.create_task(s.say(text))
            await _until(lambda: phone.says)
            conn.push(SayAck(phone.says[0]["speech_id"], "done", provider="system", played_ms=12670))
            await asyncio.wait_for(saying, 1)
        warned = [e for e in logs if "结尾多半没念出来" in e["event"]]
        assert len(warned) == 1
        assert warned[0]["字数"] == len(text) and warned[0]["已播毫秒"] == 12670
        assert text not in str(warned[0])
        conn.close()
        await run

    def test_truncation_rule(self):
        assert looks_truncated(298, 12670) and looks_truncated(335, 32595)
        assert not looks_truncated(229, 39666), "正常语速的长句不报"
        assert not looks_truncated(62, 6601), "短句不看（中英混排一个字符很快）"
        assert not looks_truncated(300, None)
        assert not looks_truncated(600, 40000, "en") and looks_truncated(600, 9000, "en")

    async def test_late_and_foreign_acks_are_ignored(self):
        sent: list[dict] = []

        async def send(frame):
            sent.append(frame)

        player = ClientSpeechPlayer(send, start_timeout=1)
        play = asyncio.create_task(player.play("你好", priority=4, kind="reply"))
        await _until(lambda: sent)
        player.on_ack(SayAck("s999", "done"))
        player.on_ack(SayAck("s0", "started"))
        await _settle(5)
        assert not play.done()
        player.on_ack(SayAck(sent[0]["speech_id"], "done", played_ms=300))
        assert await play is PlaybackResult.COMPLETED
        assert player.last.played_ms == 300

    async def test_cloud_chars_go_to_their_own_counter(self):
        tl = Timeline()
        ledger = UsageLedger(None, owner="test")
        s, conn, phone, _ = _phone_session(
            tl,
            phone_kw={"provider": "volcano", "cloud_chars": True},
            on_client_tts_usage=ledger.note_client_tts,
        )
        run = asyncio.create_task(s.run())
        await s.say("好的，我这就去办。")
        await s.say(DONE)
        snap = ledger.snapshot()
        assert snap["tts_chars"] == 0, "网关一个字都没合成"
        assert snap["client_tts_utterances"] == 2
        assert snap["client_tts_cloud_chars"] == len("好的，我这就去办。") + len(DONE)
        conn.close()
        await run

    async def test_system_voice_costs_nothing(self):
        tl = Timeline()
        ledger = UsageLedger(None, owner="test")
        s, conn, phone, _ = _phone_session(tl, on_client_tts_usage=ledger.note_client_tts)
        run = asyncio.create_task(s.run())
        await s.say(DONE)
        snap = ledger.snapshot()
        assert snap["client_tts_utterances"] == 1 and snap["client_tts_cloud_chars"] == 0
        conn.close()
        await run


# ── 切换：手机切回火山 ───────────────────────────────


class TestModeSwitch:
    async def test_switching_back_to_server_uses_volc_again(self):
        tl = Timeline()
        tts = FakeTts(frames_per_call=4)
        s, conn, phone, modes = _phone_session(tl, tts=tts)
        run = asyncio.create_task(s.run())
        await s.say("第一句。")
        conn.push(TtsMode(client=False))
        await _until(lambda: modes == [False])
        assert s.client_tts is False
        await s.say("第二句。")
        assert tts.spoken == ["第二句。"], "切回火山：网关合成"
        assert _frames(tl) == 4, "下行音频又推起来了"
        conn.push(TtsMode(client=True))
        await _until(lambda: modes == [False, True])
        await s.say("第三句。")
        assert phone.texts() == ["第一句。", "第三句。"]
        assert tts.spoken == ["第二句。"]
        conn.close()
        await run

    async def test_switching_back_mid_sentence_releases_the_floor(self):
        tl = Timeline()
        s, conn, phone, modes = _phone_session(tl, phone_kw={"mode": "start_only"})
        run = asyncio.create_task(s.run())
        saying = asyncio.create_task(s.say(LONG))
        await _until(lambda: phone.says)
        conn.push(TtsMode(client=False))
        await asyncio.wait_for(saying, 1)
        assert not s._speaking.locked()
        conn.close()
        await run

    async def test_a_server_session_ignores_nothing_and_can_switch_to_client(self):
        """hello 没要（老 App 先连上、设置后改）：tts_mode client 照样能切过来。"""
        tl = Timeline()
        s, conn, phone, modes = _phone_session(tl)
        s._client_tts = False
        run = asyncio.create_task(s.run())
        conn.push(TtsMode(client=True))
        await _until(lambda: modes == [True])
        await s.say("切过来了。")
        assert phone.texts() == ["切过来了。"]
        conn.close()
        await run


# ── 打断：按住说话、挂断 ─────────────────────────────


class TestInterrupt:
    async def test_press_to_talk_stops_the_phone_sentence(self):
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"ms_per_char": 20})
        run = asyncio.create_task(s.run())
        saying = asyncio.create_task(s.say(LONG))
        await _until(lambda: phone.says)
        await _settle(10)
        conn.push(TalkStart())
        await asyncio.wait_for(saying, 1)
        sid = phone.says[0]["speech_id"]
        assert ("打断", sid) in phone.aborts, "带编号的 say_abort：手机只停这一句"
        assert ("played", LONG) not in tl.items
        conn.close()
        await run

    async def test_cancelled_sentence_stops_on_the_phone(self):
        """问候语念着用户退出了会话页（ws_server 取消问候任务，2026-11-08）：手机那句
        也得停——带编号的 say_abort，手机只停这一句。"""
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"ms_per_char": 20})
        run = asyncio.create_task(s.run())
        greeting = asyncio.create_task(s.say(LONG))
        await _until(lambda: phone.says)
        await _settle(10)
        greeting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await greeting
        sid = phone.says[0]["speech_id"]
        assert ("不念了", sid) in phone.aborts
        assert ("played", LONG) not in tl.items
        conn.close()
        await run

    async def test_hangup_mid_sentence_aborts_it(self):
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl, phone_kw={"ms_per_char": 20})
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _until(lambda: s.call_active)
        reading = asyncio.create_task(s.report(LONG, None, topic=ReportTopic("t1", "done", "s1")))
        await _until(lambda: phone.says)
        conn.push(CallEnd())
        assert await asyncio.wait_for(reading, 1) == "cut"
        assert phone.aborts[-1] == ("挂断了", phone.says[0]["speech_id"])
        conn.close()
        await run


# ── 撤回、让位、重念、按键（接线和 run_session 一样）─────────


class PhoneRig(Rig):
    """同一套 Rig，换成手机本机播报：每句话发 say，手机按字数播完回 done。"""

    def __init__(self, *, ms_per_char: float = 2.0, **kw) -> None:
        super().__init__(**kw)
        self.phone = FakePhone(self.tl, self.conn, ms_per_char=ms_per_char)
        old = self.session
        handler = old._dtmf_handler
        hooks = self.tl.hooks()
        hooks["on_say_abort"] = self.phone.on_say_abort
        from test_session import _session as make

        self.session = make(
            self.conn,
            asr=old._asr,
            tts=self.tts,
            vad=None,
            greeting="",
            ptt_endpoint_seconds=0.01,
            call_vad_factory=FakeCallVad,
            call_greeting="",
            call_hangover_ms=100,
            call_preroll_ms=60,
            call_unmute_guard_ms=0,
            call_uplink_ready_frames=0,
            agent_state=lambda: self.agent["status"],
            dtmf_handler=handler,
            lazy_digits=frozenset({"3", "0"}),
            client_tts=True,
            client_asr=True,
            on_say=self.phone.on_say,
            **hooks,
        )
        self.client.report_tracker = self.session
        self.client.on_report = self.session.report
        self.client.on_report_expected = self.session.expect_report
        self.client.on_task_status = self.session.retract_progress
        self.client.call_probe = lambda: self.session.call_active

    def said(self, mark: int = 0) -> list[str]:
        return [e[1] for e in self.tl.items[mark:] if e[0] == "say"]

    async def saying(self, text: str) -> None:
        await _until(lambda: self.phone.playing and self.phone.says[-1]["text"] == text, limit=4000)

    async def quiet(self) -> None:
        # 和 test_progress_repeat.Rig.quiet 一样按墙上时钟给期限（Windows 上 sleep(0.002) 常常当场就回来）
        deadline = time.monotonic() + QUIET_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(0.002)
            if (
                not self.session._speaking.locked()
                and not self.session._playing_now()
                and not self.session._lazy_queued
                and not [t for t in self.session._dtmf_tasks if not t.done()]
            ):
                await asyncio.sleep(0.01)
                return
        raise AssertionError("一直没安静下来")


class TestFloorWithPhone:
    async def test_a_request_makes_the_report_yield_and_the_report_is_reread(self):
        """汇报念着，一条「要你批准」到了：汇报停（带编号的 say_abort）、交还分发器，先念请求，
        再从头念汇报——和服务端播报一模一样。"""
        rig = PhoneRig(ms_per_char=5.0)
        await rig.start()
        done = rig.item("done", task_id="t2", text=LONG)
        reading = asyncio.create_task(rig.read_report(done))
        await rig.saying(_script(done))
        report_id = rig.phone.says[-1]["speech_id"]
        request = _request(rig, task_id="t1")
        await rig.event(id="t1", status="needs_confirm", announcement=REQUEST, announced=False)
        with pytest.raises(ReportYielded):
            await reading
        assert rig.tasks.marked == [], "让位的汇报没销账"
        await rig.read_report(request)
        await rig.read_report(done)
        await rig.quiet()
        assert rig.said() == [_script(done), _script(request), _script(done)]
        assert rig.phone.aborts == [("让位给更要紧的话", report_id)]
        assert [f["kind"] for f in rig.phone.says] == ["report", "request", "report"]
        assert rig.tasks.marked == ["t1", "t2"]
        assert rig.tts.spoken == []
        await rig.stop()

    async def test_pressing_5_during_a_report_confirms_then_rereads_it(self):
        """汇报念着按 5：确认句（最高档）插进来，汇报排回去从头念、念完才销账。"""
        rig = _with_auto(PhoneRig(ms_per_char=5.0))
        await rig.start()
        reading = asyncio.create_task(rig.read_report(rig.item("done", task_id="t1", text=LONG)))
        await rig.saying(_script(rig.item("done", task_id="t1", text=LONG)))
        rig.press("5")
        await reading
        await rig.quiet()
        script = _script(rig.item("done", task_id="t1", text=LONG))
        assert rig.said() == [script, "自动批准已打开。", script]
        assert rig.phone.says[1]["kind"] == "confirm" and rig.phone.says[1]["priority"] == 5
        assert rig.tasks.marked == ["t1"], "只在完整念完那一遍之后销账一次"
        await rig.stop()

    async def test_deciding_mid_request_retracts_it_and_confirms(self):
        rig = _with_auto(PhoneRig(ms_per_char=5.0))
        _running(rig)
        await rig.start()
        request = _request(rig)
        await rig.event(id="t1", status="needs_confirm", announcement=REQUEST, announced=False)
        mark = rig.mark()
        reading = asyncio.create_task(rig.read_report(request))
        await rig.saying(_script(request))
        request_id = rig.phone.says[-1]["speech_id"]
        rig.press("1")  # D1：念着「要你批准」也当场处理
        await asyncio.wait_for(reading, 5)
        await rig.quiet()
        said = rig.said(mark)
        assert said[0] == _script(request)
        assert DECISION_CONFIRM_ALLOW in said, "决定确认紧跟着念"
        assert any(sid == request_id for _, sid in rig.phone.aborts), "那句请求带编号作废"
        assert rig.tts.spoken == []
        await rig.stop()

    async def test_auto_key_mid_request_retracts_it(self):
        rig = _with_auto(PhoneRig(ms_per_char=5.0))
        _running(rig)
        await rig.start()
        request = _request(rig)
        await rig.event(id="t1", status="needs_confirm", announcement=REQUEST, announced=False)
        reading = asyncio.create_task(rig.read_report(request))
        await rig.saying(_script(request))
        rig.press("5")
        await asyncio.wait_for(reading, 5)
        await rig.quiet()
        assert DECISION_CONFIRM_AUTO in rig.said()
        await rig.stop()

    async def test_key_0_replays_the_last_report_as_text(self):
        rig = PhoneRig()
        _running(rig)
        await rig.start()
        item = rig.item("done", task_id="t0", text=DONE)
        await rig.read_report(item)
        await rig.quiet()
        mark = rig.mark()
        rig.press("0")
        await _until(lambda: rig.said(mark))
        await rig.quiet()
        assert rig.said(mark) == [_script(item)], "重听：手机按字重新合成（没有留着的音频）"
        assert rig.phone.says[-1]["kind"] == "recall"
        await rig.stop()

    async def test_key_0_while_reading_restarts_with_a_new_speech_id(self):
        rig = PhoneRig(ms_per_char=5.0)
        _running(rig)
        await rig.start()
        item = rig.item("done", task_id="t0", text=LONG)
        reading = asyncio.create_task(rig.read_report(item))
        await rig.saying(_script(item))
        first = rig.phone.says[-1]["speech_id"]
        rig.press("0")
        await _until(lambda: len(rig.phone.says) >= 2)
        second = rig.phone.says[-1]["speech_id"]
        assert second != first and rig.phone.says[-1]["text"] == _script(item)
        assert ("重听，从头念", first) in rig.phone.aborts
        await asyncio.wait_for(reading, 5)
        await rig.stop()

    async def test_key_3_progress_is_a_recall_say(self):
        rig = PhoneRig()
        _running(rig)
        await rig.start()
        mark = rig.mark()
        rig.press("3")
        await _until(lambda: rig.said(mark))
        await rig.quiet()
        assert rig.phone.says[-1]["kind"] == "recall"
        assert rig.tts.spoken == []
        await rig.stop()


# ── 半双工、回声兜底（和手机本机识别一起用）────────────────


class TestHalfDuplexAndEcho:
    async def test_the_gate_stays_closed_until_the_phone_is_done(self):
        tl = Timeline()
        drops: list = []

        async def on_drop(uid, reason):
            drops.append((uid, reason))

        s, conn, phone, _ = _phone_session(
            tl, phone_kw={"mode": "start_only"}, client_asr=True, on_utterance_drop=on_drop
        )
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _until(lambda: tl.phases() and tl.phases()[-1] == "listening")
        saying = asyncio.create_task(s.say(LONG))
        await _until(lambda: phone.says)
        await _settle(10)
        assert tl.phases()[-1] == "speaking"
        conn.push(UtteranceStart("c1"))
        await _until(lambda: drops)
        assert drops[0][0] == "c1", "手机还在念：门关着，这一句不认"
        conn.push(SayAck(phone.says[0]["speech_id"], "done", played_ms=100))
        await asyncio.wait_for(saying, 1)
        await _until(lambda: tl.phases()[-1] == "listening")
        conn.close()
        await run

    async def test_echo_of_the_phone_sentence_is_dropped(self):
        tl = Timeline()
        asked, responder = _asker("收到，我这就去办，完成之后回拨给你。")
        s, conn, phone, _ = _phone_session(tl, client_asr=True, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _until(lambda: tl.phases() and tl.phases()[-1] == "listening")
        await s.say("测试全部通过，一共四十二条用例。")
        await _until(lambda: tl.phases()[-1] == "listening")
        with capture_logs() as logs:
            conn.push(UtteranceStart("c2"))
            _say(conn, "c2", final="测试全部通过，一共四十二条用例。")
            await _settle(50)
        assert asked == [], "手机念的那句被麦克风录回来：按回声丢掉"
        assert any("回声" in e["event"] for e in logs)
        conn.close()
        await run


# ── 延迟打点 ─────────────────────────────────────────


class TestLatency:
    def test_book_summarises_by_source(self):
        book = SpeechLatencyBook()
        for ms in (40, 60, 80):
            book.add("手机·系统语音", ms, round_trip_ms=ms + 30)
        book.add("火山（网关）", 420)
        lines = {line["来源"]: line for line in book.summary()}
        assert lines["手机·系统语音"]["句数"] == 3
        assert lines["手机·系统语音"]["首包p50"] == 60
        assert lines["手机·系统语音"]["网关量p90"] == 110
        assert lines["火山（网关）"]["首包p50"] == 420

    async def test_each_sentence_logs_and_the_connection_summarises(self):
        tl = Timeline()
        s, conn, phone, _ = _phone_session(tl)
        with capture_logs() as logs:
            run = asyncio.create_task(s.run())
            await s.say("好的。")
            await s.say("收到。")
            conn.close()
            await run
        lines = [e for e in logs if e["event"] == "播报延迟"]
        assert len(lines) == 2 and lines[0]["来源"] == "手机·系统语音" and lines[0]["首包毫秒"] == 37
        summary = [e for e in logs if e["event"] == "播报延迟汇总"]
        assert summary and summary[0]["句数"] == 2 and summary[0]["时机"] == "连接结束"

    async def test_server_tts_first_packet_goes_into_the_same_book(self):
        tl = Timeline()
        tts = FakeTts(frames_per_call=4)
        s, conn, phone, _ = _phone_session(tl, tts=tts)
        s._client_tts = False
        with capture_logs() as logs:
            run = asyncio.create_task(s.run())
            await s.say("好的。")
            conn.close()
            await run
        assert [e["来源"] for e in logs if e["event"] == "播报延迟"] == ["火山（网关）"]
        assert any(e["event"] == "播报延迟汇总" and e["来源"] == "火山（网关）" for e in logs)
