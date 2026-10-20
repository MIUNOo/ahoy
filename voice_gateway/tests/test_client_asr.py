# SPDX-License-Identifier: AGPL-3.0-only
"""手机本机识别（2026-10-20）：手机不送音频、改送识别好的字，网关的状态机照旧说了算。

守的几条：

- **一条火山连接都不开**：不开请求、不送音频、不预握备用连接，账本上识别秒数是 0；
- 「这一刻许不许听」和音频那条路同一套：接通中、agent 在说（半双工 + 回声保护期）、
  agent 在干活 / 等你、静音，门都关着——手机说「有人声」也不认，回 ``utterance_drop``；
- 静音 / 挂断时没说完的那一句丢掉（手机的定稿晚到也不派）；说完了的照常派；
- 回声兜底照样对字比；按住打断、按键照旧；
- 协商：``hello.asr = client`` → 网关报 ``client_asr`` 能力、回 ``asr_mode``；老客户端不受影响。
"""

from __future__ import annotations

import asyncio
import json

from structlog.testing import capture_logs
from test_hangup_redial import _asker
from test_session import FakeTts, ScriptedAsr, ScriptedTransport, _ctx, _session
from test_session_call import QUIET, VOICE, FakeCallVad, _settle
from test_stale_report import Timeline, TimelineTransport, _until
from test_ws_server import FakeServerConn, _drain, _hello

from voice_gateway import ws_server
from voice_gateway.latency import LatencyBook, percentile
from voice_gateway.transport import (
    AsrMode,
    AudioIn,
    CallEnd,
    CallStart,
    ClientTranscript,
    DtmfIn,
    Mute,
    TalkEnd,
    TalkInterrupt,
    TalkStart,
    UtteranceStart,
)
from voice_gateway.usage import UsageLedger
from voice_gateway.ws_server import CLIENT_ASR, GATEWAY_CAPABILITIES, WsConnection


class SpyAsr(ScriptedAsr):
    """火山那头：记下有没有人想握手 / 保温——本机识别时这些一次都不许发生。"""

    def __init__(self) -> None:
        super().__init__()
        self.prewarms: list[str] = []
        self.keep_warm = False
        self.keep_warm_set: list[bool] = []

    def prewarm(self, reason: str) -> None:
        self.prewarms.append(reason)

    def __setattr__(self, name, value):
        if name == "keep_warm" and "keep_warm_set" in self.__dict__:
            self.keep_warm_set.append(value)
        super().__setattr__(name, value)


def _assert_no_volc(asr: SpyAsr) -> None:
    assert asr.utterances == 0, "开了火山请求"
    assert asr.fed == [], "往火山送了音频"
    assert asr.prewarms == [], "预握了火山备用连接"
    assert True not in asr.keep_warm_set, "让火山备用连接保温了"


def _text_call(tl: Timeline, *, responder=None, agent=None, tts=None, drops=None, modes=None, **kw):
    conn = TimelineTransport(tl)
    asr = SpyAsr()
    extra = {}
    if responder is not None:
        extra["responder"] = responder
    if agent is not None:
        extra["agent_state"] = lambda: agent["status"]

    async def on_drop(uid, reason):
        if drops is not None:
            drops.append((uid, reason))
        tl.items.append(("drop", uid, reason))

    async def on_mode(client):
        if modes is not None:
            modes.append(client)

    s = _session(
        conn,
        asr=asr,
        tts=tts or FakeTts(frames_per_call=4),
        vad=None,
        greeting="",
        ptt_endpoint_seconds=0.01,
        call_vad_factory=FakeCallVad,
        call_greeting="在呢，你说。",
        call_hangover_ms=100,
        call_preroll_ms=60,
        call_unmute_guard_ms=0,
        client_asr=True,
        on_utterance_drop=on_drop,
        on_asr_mode=on_mode,
        **tl.hooks(),
        **extra,
        **kw,
    )
    s.player._frame_ms = 2
    return s, conn, asr


def _say(conn, uid: str, *parts: str, final: str | None = None, latency=None) -> None:
    for text in parts:
        conn.push(ClientTranscript(uid, text, final=False))
    if final is not None:
        conn.push(ClientTranscript(uid, final, final=True, latency=latency))


# ── 帧 ──────────────────────────────────────────────


class TestFrames:
    async def test_text_mode_frames_become_events(self):
        fake = FakeServerConn(
            [
                json.dumps({"type": "asr_mode", "mode": "client"}),
                json.dumps({"type": "utterance_start", "utterance_id": "u1"}),
                json.dumps({"type": "utterance_start", "utterance_id": "u2", "ptt": True}),
                json.dumps({"type": "transcript", "utterance_id": "u1", "text": "看下", "final": False}),
                json.dumps(
                    {
                        "type": "transcript",
                        "utterance_id": "u1",
                        "text": "看下磁盘",
                        "final": True,
                        "latency": {"endpoint_to_final_ms": 180},
                    }
                ),
                json.dumps({"type": "asr_mode", "mode": "server"}),
            ]
        )
        assert await _drain(fake) == [
            AsrMode(client=True),
            UtteranceStart("u1", ptt=False),
            UtteranceStart("u2", ptt=True),
            ClientTranscript("u1", "看下", final=False),
            ClientTranscript("u1", "看下磁盘", final=True, latency={"endpoint_to_final_ms": 180}),
            AsrMode(client=False),
        ]

    async def test_malformed_text_frames_are_ignored(self):
        fake = FakeServerConn(
            [
                json.dumps({"type": "asr_mode", "mode": "phone"}),
                json.dumps({"type": "utterance_start"}),
                json.dumps({"type": "utterance_start", "utterance_id": 7}),
                json.dumps({"type": "transcript", "utterance_id": "u1", "text": "x"}),
                json.dumps({"type": "transcript", "utterance_id": "u1", "final": True}),
                json.dumps({"type": "transcript", "text": "x", "final": True}),
            ]
        )
        assert await _drain(fake) == []

    async def test_hello_can_ask_for_client_asr(self):
        conn = WsConnection(FakeServerConn([json.dumps({"type": "hello", "asr": "client"})]))
        await conn.handshake("")
        assert conn.client_asr is True
        old = WsConnection(FakeServerConn([_hello()]))
        await old.handshake("")
        assert old.client_asr is False, "老客户端不带 asr：照旧送音频"

    def test_capability_is_advertised(self):
        assert CLIENT_ASR == "client_asr"
        assert CLIENT_ASR in GATEWAY_CAPABILITIES
        assert CLIENT_ASR in ws_server.gateway_health()["capabilities"]

    def test_the_protocol_table_lists_the_frames(self):
        doc = ws_server.__doc__ or ""
        for frame in ("``asr_mode {mode}``", "``utterance_start", "``transcript {utterance_id", "``utterance_drop", "``capabilities {capabilities}``"):
            assert frame in doc, frame

    async def test_the_session_built_for_a_client_asr_connection_starts_in_text_mode(self):
        conn = WsConnection(FakeServerConn([json.dumps({"type": "hello", "asr": "client"})]))
        await conn.handshake("")

        async def responder(text):
            return None

        responder.handle_dtmf = lambda digit: None  # type: ignore[attr-defined]
        session = ws_server._make_session(conn, SpyAsr(), FakeTts(), responder, _ctx())
        assert session.client_asr is True
        legacy = WsConnection(FakeServerConn([_hello()]))
        await legacy.handshake("")
        assert ws_server._make_session(legacy, SpyAsr(), FakeTts(), responder, _ctx()).client_asr is False


# ── 按住说话 ─────────────────────────────────────────


class TestPushToTalk:
    async def test_press_speak_release_dispatches_the_phone_text(self):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, asr = _text_call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(TalkStart())
        conn.push(UtteranceStart("p1", ptt=True))
        _say(conn, "p1", "看一下", "看一下磁盘")
        conn.push(TalkEnd())
        await _settle(20)
        assert asked == [], "定稿还没来"
        _say(conn, "p1", final="看一下磁盘。")
        await _until(lambda: asked)
        assert asked == ["看一下磁盘。"]
        _assert_no_volc(asr)
        conn.close()
        await run

    async def test_a_final_before_release_is_held_until_release(self):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, asr = _text_call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(TalkStart())
        conn.push(UtteranceStart("p1", ptt=True))
        _say(conn, "p1", final="跑一下测试")
        await _settle(30)
        assert asked == [], "还按着：先攒着"
        conn.push(TalkEnd())
        await _until(lambda: asked)
        assert asked == ["跑一下测试"]
        conn.close()
        await run

    async def test_an_empty_final_ends_quickly_without_dispatch(self):
        tl = Timeline()
        asked, responder = _asker()
        s, conn, _ = _text_call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(TalkStart())
        conn.push(UtteranceStart("p1", ptt=True))
        conn.push(TalkEnd())
        _say(conn, "p1", final="")
        await _until(lambda: s._ptt_flush is None or s._ptt_flush.done(), limit=300)
        assert asked == []
        conn.close()
        await run

    async def test_a_forced_release_drops_the_sentence(self):
        tl = Timeline()
        drops: list = []
        asked, responder = _asker()
        s, conn, _ = _text_call(tl, responder=responder, drops=drops)
        run = asyncio.create_task(s.run())
        conn.push(TalkStart())
        conn.push(UtteranceStart("p1", ptt=True))
        _say(conn, "p1", "删掉这个")
        conn.push(TalkEnd(discard=True))
        await _settle(20)
        _say(conn, "p1", final="删掉这个文件")
        await asyncio.sleep(0.05)
        assert asked == [], "没松手 = 没说完，不派"
        assert drops and drops[0][0] == "p1"
        conn.close()
        await run

    async def test_text_without_a_press_is_not_accepted(self):
        tl = Timeline()
        drops: list = []
        asked, responder = _asker()
        s, conn, _ = _text_call(tl, responder=responder, drops=drops)
        run = asyncio.create_task(s.run())
        conn.push(UtteranceStart("x1", ptt=True))
        _say(conn, "x1", final="帮我提交")
        conn.push(ClientTranscript("x2", "没开始就定稿", final=True))
        await asyncio.sleep(0.05)
        assert asked == []
        assert [d[0] for d in drops] == ["x1", "x2"]
        conn.close()
        await run

    async def test_audio_in_text_mode_never_reaches_volc(self):
        tl = Timeline()
        s, conn, asr = _text_call(tl)
        run = asyncio.create_task(s.run())
        conn.push(TalkStart())
        for _ in range(10):
            conn.push(AudioIn(VOICE))
        conn.push(TalkEnd())
        await _settle(50)
        _assert_no_volc(asr)
        conn.close()
        await run


# ── 持续通话 ─────────────────────────────────────────


class TestCall:
    async def test_listening_accepts_a_sentence_and_dispatches_it(self):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, asr = _text_call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        assert tl.phases()[-1] == "listening", "本机识别不等「麦克风送来真声音」"
        conn.push(UtteranceStart("c1"))
        _say(conn, "c1", "看下", "看下磁盘")
        await _settle(10)
        assert s._ptt_active and tl.phases()[-1] == "listening"
        _say(conn, "c1", final="看下磁盘", latency={"first_partial_ms": 320, "endpoint_to_final_ms": 150, "voice_to_final_ms": 950})
        await _until(lambda: asked)
        assert asked == ["看下磁盘"]
        _assert_no_volc(asr)
        conn.close()
        await run

    async def test_nothing_opens_a_volc_connection_for_a_whole_call(self):
        tl = Timeline()
        ledger = UsageLedger(None, owner="test")
        asked, responder = _asker("收到。")
        s, conn, asr = _text_call(tl, responder=responder, on_client_utterance=ledger.note_client_asr)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=True))
        await _until(lambda: "在呢，你说。" in [i[1] for i in tl.items if i[0] == "say_start"])
        await _until(lambda: tl.phases()[-1] == "listening")
        for n in range(3):
            conn.push(UtteranceStart(f"c{n}"))
            _say(conn, f"c{n}", final=f"第{n}句")
            await _until(lambda n=n: len(asked) == n + 1)
            await _until(lambda: tl.phases()[-1] == "listening")
        conn.push(Mute(muted=True))
        conn.push(Mute(muted=False))
        conn.push(CallEnd())
        await _settle(20)
        _assert_no_volc(asr)
        assert ledger.totals()[0] == 0, "识别秒数一秒都不记"
        assert ledger.client_asr_utterances == 3
        assert ledger.snapshot()["client_asr_utterances"] == 3
        conn.close()
        await run

    async def test_while_the_agent_speaks_the_sentence_is_dropped(self):
        """半双工：念着的时候手机说「有人声」也不认（多半是回声）。"""
        tl = Timeline()
        drops: list = []
        asked, responder = _asker()
        s, conn, _ = _text_call(tl, responder=responder, drops=drops, tts=FakeTts(frames_per_call=300))
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=True))
        await _until(lambda: "speaking" in tl.phases())
        conn.push(UtteranceStart("e1"))
        _say(conn, "e1", final="在呢你说")
        await asyncio.sleep(0.05)
        assert asked == []
        assert drops and drops[0][0] == "e1" and "agent 在说" in drops[0][1]
        conn.close()
        await run

    async def test_while_the_agent_works_or_waits_the_sentence_is_dropped(self):
        tl = Timeline()
        drops: list = []
        agent = {"status": "running"}
        asked, responder = _asker()
        s, conn, _ = _text_call(tl, responder=responder, drops=drops, agent=agent)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        assert tl.phases()[-1] == "working"
        conn.push(UtteranceStart("w1"))
        _say(conn, "w1", final="旁边人说的话")
        await _settle(20)
        agent["status"] = "waiting"
        conn.push(UtteranceStart("w2"))
        _say(conn, "w2", final="批准")
        await asyncio.sleep(0.05)
        assert asked == [], "干活 / 等你时说的话不当指令（批准只认按键）"
        assert [d[1] for d in drops] == ["agent 在干活", "等你决定（只认按键）"]
        conn.close()
        await run

    async def test_connecting_drops_the_sentence(self):
        tl = Timeline()
        drops: list = []
        s, conn, _ = _text_call(tl, drops=drops, tts=FakeTts(frames_per_call=300))
        s._greeting_pending = True  # 问候语还没开念那一下
        s._call_active = True
        assert s._client_gate_closed_reason() == "正在接通"

    async def test_muting_mid_sentence_drops_it_even_if_the_final_comes_later(self):
        tl = Timeline()
        drops: list = []
        asked, responder = _asker()
        s, conn, _ = _text_call(tl, responder=responder, drops=drops)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        conn.push(UtteranceStart("m1"))
        _say(conn, "m1", "帮我删掉")
        await _settle(10)
        conn.push(Mute(muted=True))
        await _settle(10)
        _say(conn, "m1", final="帮我删掉这个")
        await asyncio.sleep(0.05)
        assert asked == [], "半句话不派活"
        assert drops and drops[0][0] == "m1"
        # 静音中开口：不认。
        conn.push(UtteranceStart("m2"))
        await _settle(10)
        assert drops[-1] == ("m2", "静音中")
        conn.push(Mute(muted=False))
        conn.push(UtteranceStart("m3"))
        _say(conn, "m3", final="取消静音之后说的")
        await _until(lambda: asked)
        assert asked == ["取消静音之后说的"]
        conn.close()
        await run

    async def test_hanging_up_mid_sentence_drops_it(self, capsys):
        tl = Timeline()
        drops: list = []
        asked, responder = _asker()
        s, conn, _ = _text_call(tl, responder=responder, drops=drops)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        conn.push(UtteranceStart("h1"))
        _say(conn, "h1", "删掉这个")
        await _settle(10)
        conn.push(CallEnd())
        await _settle(10)
        _say(conn, "h1", final="删掉这个文件")
        await asyncio.sleep(0.05)
        assert asked == []
        assert drops and drops[0][0] == "h1"
        assert "挂断时这句没说完，丢弃：删掉这个" in capsys.readouterr().out
        conn.close()
        await run

    async def test_a_sentence_finished_before_hang_up_is_dispatched_but_not_answered(self):
        tl = Timeline()
        asked, responder = _asker("收到，我这就去办。")
        gate = asyncio.Event()

        async def slow(text):
            await gate.wait()
            return await responder(text)

        s, conn, _ = _text_call(tl, responder=slow)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        conn.push(UtteranceStart("f1"))
        _say(conn, "f1", final="帮我看一下日志")
        await _settle(20)
        conn.push(CallEnd())
        await _settle(10)
        gate.set()
        await _until(lambda: asked)
        await asyncio.sleep(0.05)
        assert asked == ["帮我看一下日志"], "说完了的话不白说"
        assert not any(i[0] == "say_start" and i[1].startswith("收到") for i in tl.items), "挂断之后回话不念"
        conn.close()
        await run

    async def test_echo_guard_applies_to_phone_text(self):
        """手机把 agent 刚念的话识别回来了：照样按回声丢掉。"""
        tl = Timeline()
        asked, responder = _asker()
        notices: list[str] = []

        async def on_notice(message):
            notices.append(message)

        s, conn, _ = _text_call(tl, responder=responder, on_notice=on_notice)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        await s.say("好的，我继续做，完成之后回拨给你。")
        await _until(lambda: tl.phases()[-1] == "listening")
        conn.push(UtteranceStart("echo"))
        _say(conn, "echo", final="好的我继续做完成之后回拨给你")
        await _until(lambda: notices)
        await asyncio.sleep(0.02)
        assert asked == []
        assert "回声" in notices[0]
        conn.close()
        await run

    async def test_hold_to_interrupt_uses_phone_text(self):
        tl = Timeline()
        agent = {"status": "running"}
        interrupted: list[int] = []
        asked, responder = _asker("好的。")

        async def on_interrupt():
            interrupted.append(1)
            agent["status"] = "idle"

        s, conn, asr = _text_call(tl, responder=responder, agent=agent, on_interrupt=on_interrupt)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(TalkInterrupt())
        conn.push(UtteranceStart("i1", ptt=True))
        _say(conn, "i1", "换个做法")
        conn.push(TalkEnd())
        _say(conn, "i1", final="换个做法，先写测试")
        await _until(lambda: asked)
        assert interrupted == [1]
        assert asked == ["换个做法，先写测试"]
        _assert_no_volc(asr)
        conn.close()
        await run

    async def test_hotkeys_still_work(self):
        tl = Timeline()
        pressed: list[str] = []

        async def dtmf(digit):
            pressed.append(digit)
            return None

        s, conn, _ = _text_call(tl, dtmf_handler=dtmf)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        conn.push(DtmfIn("1"))
        await _until(lambda: pressed)
        assert pressed == ["1"]
        conn.close()
        await run

    async def test_a_final_without_a_start_is_accepted_only_while_listening(self):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, _ = _text_call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(ClientTranscript("n1", "没先说开始", final=True))
        await _until(lambda: asked)
        assert asked == ["没先说开始"]
        conn.close()
        await run

    async def test_an_empty_final_returns_to_listening_at_once(self):
        tl = Timeline()
        s, conn, _ = _text_call(tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        conn.push(UtteranceStart("z1"))
        await _settle(10)
        _say(conn, "z1", final="")
        await _until(lambda: tl.phases()[-1] == "listening" and not s._ptt_active, limit=300)
        assert s._ptt_flush is None or s._ptt_flush.done()
        conn.close()
        await run

    async def test_no_uplink_alarm_in_text_mode(self, monkeypatch):
        from voice_gateway import session as session_mod

        monkeypatch.setattr(session_mod, "CALL_UPLINK_CHECK_SECONDS", 0.01)
        notices: list[str] = []

        async def on_notice(message):
            notices.append(message)

        tl = Timeline()
        s, conn, _ = _text_call(tl, on_notice=on_notice)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await asyncio.sleep(0.05)
        assert notices == [], "手机本来就不送音频，不报「收不到声音」"
        conn.close()
        await run


# ── 切换识别方式 ──────────────────────────────────────


class TestSwitching:
    async def test_switching_back_to_volc_mid_call_restores_the_audio_gate(self):
        tl = Timeline()
        modes: list[bool] = []
        drops: list = []
        asked, responder = _asker("收到。")
        s, conn, asr = _text_call(tl, responder=responder, modes=modes, drops=drops)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        conn.push(UtteranceStart("s1"))
        _say(conn, "s1", "说到一半")
        await _settle(10)
        conn.push(AsrMode(client=False))  # 手机识别器出错，切回火山
        await _settle(10)
        assert modes == [False]
        assert drops and drops[0][0] == "s1", "两种输入拼不成一句：那半句丢掉"
        assert s.client_asr is False
        assert asr.prewarms == ["切回火山识别"]
        for pcm in [VOICE] * 3 + [QUIET] * 6:
            conn.push(AudioIn(pcm))
        await _settle(100)
        assert asr.utterances == 1, "切回来之后音频照老路走门、开火山"
        conn.close()
        await run

    async def test_switching_to_client_mode_stops_volc_and_acks(self):
        tl = Timeline()
        modes: list[bool] = []
        s, conn, asr = _text_call(tl, modes=modes)
        s._client_asr = False  # 先是老样子
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        assert asr.prewarms == ["通话开始"]
        conn.push(AsrMode(client=True))
        await _settle(10)
        assert modes == [True]
        assert asr.keep_warm is False
        conn.push(AsrMode(client=True))
        await _settle(10)
        assert modes == [True, True], "重复的也回一声确认"
        conn.close()
        await run


# ── run_session：协商 ─────────────────────────────────


class TestNegotiation:
    async def test_capabilities_and_ack_are_sent_after_the_handshake(self, monkeypatch):
        sent_modes: list = []

        class FakeSession:
            def __init__(self, conn):
                self.client_asr = conn.client_asr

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

            call_active = False

            async def run(self):
                await asyncio.sleep(0)

        def fake_make_session(conn, *a, **kw):
            sent_modes.append(kw.get("ledger"))
            return FakeSession(conn)

        class FakeCM:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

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

        from test_ws_server import FakeTasks

        monkeypatch.setattr(ws_server, "TaskClient", lambda *a, **kw: FakeTasks([]))
        monkeypatch.setattr(ws_server, "event_hub", FakeHub)
        monkeypatch.setattr(ws_server, "AsrSession", FakeCM)
        monkeypatch.setattr(ws_server, "TtsClient", FakeCM)
        monkeypatch.setattr(ws_server, "DialogRouter", FakeRouter)
        monkeypatch.setattr(ws_server, "_make_session", fake_make_session)
        monkeypatch.setattr(ws_server, "asr_credentials", lambda s: None)
        monkeypatch.setattr(ws_server, "tts_credentials", lambda s: None)

        fake = FakeServerConn([json.dumps({"type": "hello", "asr": "client"})])
        conn = WsConnection(fake)
        await conn.handshake("")
        await ws_server.run_session(conn)
        kinds = [f["type"] for f in fake.text_frames]
        assert "capabilities" in kinds
        caps = next(f for f in fake.text_frames if f["type"] == "capabilities")
        assert caps["capabilities"] == list(GATEWAY_CAPABILITIES)
        assert {"type": "asr_mode", "mode": "client"} in fake.text_frames
        assert sent_modes and sent_modes[0] is not None, "账本交给了会话（记手机识别的句数）"

        legacy = FakeServerConn([_hello()])
        legacy_conn = WsConnection(legacy)
        await legacy_conn.handshake("")
        await ws_server.run_session(legacy_conn)
        assert not any(f["type"] == "asr_mode" for f in legacy.text_frames), "老客户端不切"
        assert any(f["type"] == "capabilities" for f in legacy.text_frames)

    async def test_notifiers_send_the_frames(self):
        fake = FakeServerConn()
        ledger = UsageLedger(None, owner="t")
        on_mode, on_drop, on_utt = ws_server._client_asr_notifiers(WsConnection(fake), ledger)
        await on_mode(True)
        await on_mode(False)
        await on_drop("u9", "静音中")
        on_utt()
        assert fake.text_frames == [
            {"type": "asr_mode", "mode": "client"},
            {"type": "asr_mode", "mode": "server"},
            {"type": "utterance_drop", "utterance_id": "u9", "reason": "静音中"},
        ]
        assert ledger.client_asr_utterances == 1


# ── 延迟打点 ─────────────────────────────────────────


class TestLatency:
    def test_percentiles(self):
        assert percentile([], 50) is None
        assert percentile([100.0], 90) == 100.0
        values = [float(v) for v in range(1, 11)]
        assert percentile(values, 50) == 5.0
        assert percentile(values, 90) == 9.0

    def test_volc_book_measures_endpoint_to_final(self):
        book = LatencyBook()
        book.begin(1, at=10.0)
        assert book.partial(1, at=10.4) == 400
        assert book.partial(1, at=10.5) is None, "只记第一个"
        assert book.final(1, at=11.0) is None, "端点之前的定稿不算"
        book.endpoint(1, at=12.0, hangover=0.8)
        fields = book.final(1, at=12.25)
        assert fields == {"来源": "火山", "首字毫秒": 400, "说完到定稿毫秒": 250, "末尾人声到定稿毫秒": 1050}
        assert book.final(1, at=12.5) is None, "一句只记一次"
        book.begin(2, at=20.0)
        book.forget(2)
        book.endpoint(2, at=21.0)
        assert book.final(2, at=21.1) is None, "丢弃的那句不进统计"
        summary = book.summary()
        assert summary == [
            {"来源": "火山", "句数": 1, "首字p50": 400, "首字p90": 400, "说完到定稿p50": 250, "说完到定稿p90": 250}
        ]

    def test_client_latency_is_copied(self):
        book = LatencyBook()
        assert book.client(None) is None
        assert book.client({"foo": 1}) is None
        fields = book.client({"first_partial_ms": 310.4, "endpoint_to_final_ms": 120, "voice_to_final_ms": 930})
        assert fields == {"来源": "手机", "首字毫秒": 310, "说完到定稿毫秒": 120, "末尾人声到定稿毫秒": 930}
        assert book.summary()[0]["句数"] == 1

    async def test_volc_call_logs_latency_and_a_summary_at_hang_up(self):
        from test_session_call import _call_session
        from voice_gateway.asr import Transcript

        asr, conn = ScriptedAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        with capture_logs() as logs:
            run = asyncio.create_task(session.run())
            conn.push(CallStart(greet=False))
            for pcm in [VOICE] * 3:
                conn.push(AudioIn(pcm))
            await _settle(50)
            asr.push(Transcript(text="看下", definite=False, request=1))
            await _settle(20)
            for pcm in [QUIET] * 6:
                conn.push(AudioIn(pcm))
            await _settle(100)
            asr.push(Transcript(text="看下磁盘", definite=True, request=1))
            await asyncio.sleep(0.05)
            conn.push(CallEnd())
            await _settle(50)
            conn.close()
            await run
        rows = [r for r in logs if r["event"] == "识别延迟"]
        assert rows and rows[0]["来源"] == "火山"
        assert rows[0]["说完到定稿毫秒"] is not None and rows[0]["首字毫秒"] is not None
        assert rows[0]["末尾人声到定稿毫秒"] >= rows[0]["说完到定稿毫秒"] + 90, "末尾人声 = 端点 - 收尾停顿（100ms）"
        summary = [r for r in logs if r["event"] == "识别延迟汇总"]
        assert summary and summary[0]["时机"] == "挂断" and summary[0]["句数"] == 1

    async def test_phone_latency_is_logged_with_the_same_fields(self):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, _ = _text_call(tl, responder=responder)
        with capture_logs() as logs:
            run = asyncio.create_task(s.run())
            conn.push(CallStart(greet=False))
            conn.push(UtteranceStart("l1"))
            _say(conn, "l1", final="看下", latency={"first_partial_ms": 300, "endpoint_to_final_ms": 140, "voice_to_final_ms": 940})
            await _until(lambda: asked)
            conn.push(CallEnd())
            await _settle(30)
            conn.close()
            await run
        rows = [r for r in logs if r["event"] == "识别延迟"]
        assert rows[0]["来源"] == "手机" and rows[0]["说完到定稿毫秒"] == 140
        summary = [r for r in logs if r["event"] == "识别延迟汇总"]
        assert summary[0]["来源"] == "手机" and summary[0]["说完到定稿p50"] == 140
