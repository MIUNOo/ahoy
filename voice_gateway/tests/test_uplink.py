# SPDX-License-Identifier: AGPL-3.0-only
"""上行账（2026-09-28）：一句话收到多少、一通电话收到多少，以及空请求不开。"""

from __future__ import annotations

import asyncio
import struct

from structlog.testing import capture_logs
from test_session import FakeAsr, ScriptedTransport, _session
from test_session_call import QUIET, VOICE, _call_session, _settle

from voice_gateway import session as session_mod
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.transport import AudioIn, CallEnd, CallStart, TalkEnd, TalkStart
from voice_gateway.uplink import (
    NO_AUDIO_MESSAGE,
    CallUplinkStats,
    UtteranceTally,
    describe_peak,
    pcm_peak,
    peak_dbfs,
)


def _pcm(*samples: int) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


class TestPeak:
    def test_peak_is_absolute(self):
        assert pcm_peak(_pcm(3, -1200, 40)) == 1200

    def test_empty_and_odd_bytes(self):
        assert pcm_peak(b"") == 0
        assert pcm_peak(b"\x01") == 0

    def test_dbfs(self):
        assert peak_dbfs(0) is None
        assert peak_dbfs(32767) == 0.0
        assert -7 < peak_dbfs(16384) < -5

    def test_describe_calls_out_digital_silence(self):
        assert "数字静音" in describe_peak(0)
        assert "接近数字静音" in describe_peak(2)
        assert "数字静音" not in describe_peak(500)


class TestUtteranceTally:
    def test_counts_in_and_fed(self):
        tally = UtteranceTally()
        assert tally.empty
        for _ in range(50):
            tally.note_in(b"\x10\x00" * 160)
        tally.note_fed(b"\x00" * 16000)
        assert not tally.empty
        assert tally.frames_in == 50
        assert tally.bytes_in == 50 * BYTES_PER_FRAME
        assert tally.expected_frames == 50
        assert tally.seconds_to_asr == 1.0
        fields = tally.log_fields()
        assert fields["收到帧"] == 50 and fields["送进ASR秒"] == 1.0

    def test_empty_chunk_does_not_count(self):
        tally = UtteranceTally()
        tally.note_in(b"")
        assert tally.empty and tally.frames_in == 0


class TestCallVerdict:
    def test_no_frames(self):
        assert "一帧音频都没收到" in CallUplinkStats().verdict()

    def test_digital_silence(self):
        stats = CallUplinkStats()
        for _ in range(100):
            stats.note_in(b"\x00" * BYTES_PER_FRAME, 0.01)
        assert "数字静音" in stats.verdict()

    def test_sound_but_no_voice(self):
        stats = CallUplinkStats()
        stats.note_in(_pcm(*([900] * 160)), 0.05)
        assert "VAD 从没认成人声" in stats.verdict()

    def test_normal(self):
        stats = CallUplinkStats()
        stats.note_in(_pcm(*([900] * 160)), 0.9)
        stats.utterances = 1
        assert stats.verdict() == "上行正常"
        assert stats.log_fields()["VAD最高分"] == 0.9


def _notices():
    got: list[str] = []

    async def on_notice(message: str) -> None:
        got.append(message)

    return got, on_notice


class TestEmptyPressOpensNothing:
    """iPhone 上采集断了、App 一帧都没送：以前照样开 ASR 请求、发空结束包，
    换回 `fail to resample`。现在不开，记 warning，给 App 一句人话。"""

    async def test_press_without_audio_never_touches_asr(self):
        notices, on_notice = _notices()
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(
            conn, asr=asr, vad=None, greeting="", ptt_endpoint_seconds=0.01,
            on_notice=on_notice,
        )
        with capture_logs() as logs:
            run = asyncio.create_task(session.run())
            conn.push(TalkStart())
            await asyncio.sleep(0.02)
            conn.push(TalkEnd())
            await asyncio.sleep(0.05)
            conn.close()
            await run
        assert asr.utterances == 0
        assert asr.fed == []
        assert notices == [NO_AUDIO_MESSAGE]
        warned = [e for e in logs if "一帧音频都没收到" in e["event"]]
        assert warned and warned[0]["log_level"] == "warning"
        assert warned[0]["收到帧"] == 0

    async def test_press_with_audio_logs_the_tally_on_close(self):
        notices, on_notice = _notices()
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(
            conn, asr=asr, vad=None, greeting="", ptt_endpoint_seconds=0.01,
            on_notice=on_notice,
        )
        with capture_logs() as logs:
            run = asyncio.create_task(session.run())
            conn.push(TalkStart())
            for _ in range(25):
                conn.push(AudioIn(_pcm(*([700] * 160))))
            await asyncio.sleep(0.05)
            conn.push(TalkEnd())
            await asyncio.sleep(0.05)
            conn.close()
            await run
        assert asr.utterances == 1
        assert notices == []
        closed = [e for e in logs if e["event"] == "这一句收尾"]
        assert len(closed) == 1
        assert closed[0]["收到帧"] == 25
        assert closed[0]["收到字节"] == 25 * BYTES_PER_FRAME
        assert closed[0]["送进ASR秒"] == 0.5
        assert closed[0]["方式"] == "按住说话"


class TestCallUplinkCheck:
    async def test_silent_phone_is_called_out(self, monkeypatch):
        monkeypatch.setattr(session_mod, "CALL_UPLINK_CHECK_SECONDS", 0.02)
        notices, on_notice = _notices()
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr, on_notice=on_notice)
        with capture_logs() as logs:
            run = asyncio.create_task(session.run())
            conn.push(CallStart(greet=False))
            await asyncio.sleep(0.06)
            conn.push(CallEnd())
            await _settle()
            conn.close()
            await run
        check = [e for e in logs if e["event"].startswith("持续通话上行体检")]
        assert check and check[0]["log_level"] == "warning"
        assert check[0]["收到帧"] == 0
        assert len(notices) == 1 and "没收到手机的声音" in notices[0]
        exit_line = [e for e in logs if e["event"] == "退出持续通话"]
        assert exit_line[0]["收到帧"] == 0 and exit_line[0]["log_level"] == "warning"

    async def test_all_zero_phone_is_blamed_on_the_call_switch_not_another_app(self, monkeypatch):
        """全 0 的帧：说清楚是系统电话刚切换、麦克风在恢复，不说「被别的东西占着」。"""
        monkeypatch.setattr(session_mod, "CALL_UPLINK_CHECK_SECONDS", 0.05)
        notices, on_notice = _notices()
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr, on_notice=on_notice)
        with capture_logs() as logs:
            run = asyncio.create_task(session.run())
            conn.push(CallStart(greet=False))
            for _ in range(20):
                conn.push(AudioIn(QUIET))
            await asyncio.sleep(0.1)
            conn.push(CallEnd())
            await _settle()
            conn.close()
            await run
        check = [e for e in logs if e["event"].startswith("持续通话上行体检")]
        assert check and check[0]["log_level"] == "warning"
        assert notices == [session_mod.CALL_UPLINK_SILENT_NOTICE]
        assert "系统电话刚切换" in notices[0]
        assert "占" not in notices[0]

    async def test_call_utterance_is_tallied(self, monkeypatch):
        monkeypatch.setattr(session_mod, "CALL_UPLINK_CHECK_SECONDS", 10)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        with capture_logs() as logs:
            run = asyncio.create_task(session.run())
            conn.push(CallStart(greet=False))
            for pcm in [QUIET] * 10 + [VOICE] * 4 + [QUIET] * 5:
                conn.push(AudioIn(pcm))
            await _settle(200)
            await asyncio.sleep(0.02)
            conn.push(CallEnd())
            await _settle()
            conn.close()
            await run
        closed = [e for e in logs if e["event"] == "这一句收尾"]
        assert len(closed) == 1
        # 3 帧预录 + 4 帧人声 + 5 帧停顿
        assert closed[0]["送进ASR秒"] == round(12 * BYTES_PER_FRAME / 16000, 2)
        assert closed[0]["方式"] == "持续通话"
        exit_line = [e for e in logs if e["event"] == "退出持续通话"][0]
        assert exit_line["收到帧"] == 19
        assert exit_line["开过几句"] == 1
