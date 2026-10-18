# SPDX-License-Identifier: AGPL-3.0-only
"""音频真送到火山了没有（2026-10-05）。

真机（网关 UTC 17:19:57~17:20:22）：进会话开始握备用连接，握了 **8.93 秒**；它握好的同一秒
用户开口，请求就开在这条连接上（``用了备用连接=True 用时秒=0.0``）。配置包有回执（收到响应=2
= 回执 + 报错），之后本地记「送进去 7.38 秒」，火山「消化到 0 秒」、8 秒后回 45000081 等不到
下一个包——整句被吞，日志写的却是「松手后没听到内容」。

这里用真 websocket 的假火山（``fake_volc_asr``）记**服务端真正读到的字节**：

- 备用连接正在握 / 恰好握好的那一刻开请求：老代码里也没有写错对象——假火山读到的字节和本地
  记的一样多（这两条是给「是不是写到别的连接上了」这个嫌疑结案的）。
- 真正的形状是**那条连接本身堵了**：``send()`` 成功只说明字节进了本机的发送缓冲。假火山
  回完配置包就不再读 socket，老代码照样一片片 ``send()`` 成功、照记 N 秒，服务端读到 0。
- 修法：备用连接还在握就另握一条、谁先好用谁；握得太慢（> 4 秒）的备用连接不留；收尾自检
  本地 > 0 / 服务端 = 0 打 warning；服务端回 45000081（或结束包后一声不吭）就用新连接把整句
  重送一次，只一次；记账以 ``send()`` 成功为准，写失败不吞。
"""

from __future__ import annotations

import asyncio

import pytest
from structlog.testing import capture_logs
from test_asr_utterance import CHUNK, _app_session

from voice_gateway import asr as asr_mod
from voice_gateway.constants import SAMPLE_RATE, SAMPLE_WIDTH
from fake_volc_asr import ConnPlan, FakeVolcAsr

FRAME = SAMPLE_RATE * SAMPLE_WIDTH * 20 // 1000  # 20ms


def _speech(seconds: float, tag: int = 1) -> list[bytes]:
    return [bytes([tag, (i % 250) + 1]) * (FRAME // 2) for i in range(int(seconds * 50))]


@pytest.fixture
async def volc(monkeypatch):
    fake = FakeVolcAsr()
    url = await fake.start()
    monkeypatch.setattr(asr_mod, "ASR_URL", url)
    yield fake
    await fake.aclose()


async def _spare_ready(asr) -> None:
    """等到备用连接恰好握好的那一刻。"""
    while asr._spare_job is None:
        await asyncio.sleep(0)
    await asyncio.shield(asr._spare_job)


async def _drain_results(asr) -> list:
    out = []
    while not asr._results.empty():
        item = asr._results.get_nowait()
        if item is not None:
            out.append(item)
    return out


async def _say_like_the_session(asr, frames: list[bytes], *, opened_after: float = 0.0):
    """照 ``session._AsrOpening`` 的样子说一句：请求在后台开，开好前的帧攒着，开好后补送、再直送。"""
    backlog: list[bytes] = []
    opening = asyncio.create_task(asr.begin_utterance(request=asr.reserve_request()))
    i = 0
    while not opening.done() and i < len(frames):
        backlog.append(frames[i])
        i += 1
        await asyncio.sleep(0.02 if opened_after else 0)
    await opening
    for frame in backlog:
        await asr.feed(frame)
    for frame in frames[i:]:
        await asr.feed(frame)
    await asr.end_utterance()


class TestNoWrongObject:
    """嫌疑一：备用连接正在握 / 刚握好时，音频写到了别的对象上。结论：没有。"""

    async def test_request_opened_while_the_spare_is_handshaking(self, volc):
        volc.plan = lambda no: ConnPlan(handshake_delay=0.3)
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await asyncio.sleep(0.1)  # 备用连接还要再握 0.2 秒
            frames = _speech(1.5)
            await _say_like_the_session(asr, frames, opened_after=0.2)
            results = await _drain_results(asr)
        used = [c for c in volc.conns if c.config_at is not None]
        assert len(used) == 1
        assert used[0].audio_bytes == len(b"".join(frames)), "假火山读到的就是全部音频"
        assert used[0].got_last
        assert [r.text for r in results if r.definite] == [used[0].final_text]

    async def test_request_opened_the_instant_the_spare_is_done(self, volc):
        volc.plan = lambda no: ConnPlan(handshake_delay=0.2)
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await _spare_ready(asr)  # 恰好握好的这一刻开口
            frames = _speech(1.5)
            await _say_like_the_session(asr, frames)
            results = await _drain_results(asr)
        assert volc.conns[0].config_at is not None, "用的就是备用连接"
        assert volc.conns[0].audio_bytes == len(b"".join(frames))
        assert [r.text for r in results if r.definite] == [volc.conns[0].final_text]


class TestStalledConnection:
    """真形状：连接堵在半路，send() 照样成功。"""

    async def test_audio_on_a_stalled_connection_is_resent_once_on_a_fresh_one(self, volc):
        # 第一条（备用连接）回完配置包就堵住；之后的都正常。
        volc.plan = lambda no: ConnPlan(stall_after_config=no == 1, idle_timeout=1.0)
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await _spare_ready(asr)
            frames = _speech(2.0)
            with capture_logs() as logs:
                await _say_like_the_session(asr, frames)
            results = await _drain_results(asr)
        audio = len(b"".join(frames))
        assert volc.conns[0].audio_bytes == 0, "堵住的那条：服务端一个音频字节都没读到"
        assert volc.conns[0].sent_81
        events = [e["event"] for e in logs]
        assert any(e.startswith("音频没送到火山：本地记 2.00 秒，服务端收到 0") for e in events), events
        assert "音频没送到火山，用一条新连接把这句整段重送一次" in events
        resent = [c for c in volc.conns[1:] if c.config_at is not None]
        assert len(resent) == 1, "整句只重送一次"
        assert resent[0].audio_bytes == audio, "新连接上收到的是整句"
        assert [r.text for r in results if r.definite] == [resent[0].final_text]
        assert all(r.request == 1 for r in results), "重送的结果还算这一句的请求号"

    async def test_short_sentence_resends_even_before_45000081_arrives(self, volc):
        """短句：等定稿的时限比火山的 8 秒先到。结束包发了、服务端一声不吭也算没送到。"""
        volc.plan = lambda no: ConnPlan(stall_after_config=no == 1, idle_timeout=30.0)
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await _spare_ready(asr)
            frames = _speech(0.6)
            await _say_like_the_session(asr, frames)
            results = await _drain_results(asr)
        assert volc.conns[0].audio_bytes == 0 and not volc.conns[0].sent_81
        assert volc.conns[-1].audio_bytes == len(b"".join(frames))
        assert [r.text for r in results if r.definite] == [volc.conns[-1].final_text]

    async def test_resend_happens_at_most_once(self, volc):
        volc.plan = lambda no: ConnPlan(stall_after_config=True, idle_timeout=0.5)

        class Ledger:
            seconds = 0.0

            def asr_blocked(self):
                return False

            def add_asr_seconds(self, s):
                self.seconds += s

        ledger = Ledger()
        async with _app_session(usage=ledger) as asr:
            frames = _speech(1.0)
            with capture_logs() as logs:
                await _say_like_the_session(asr, frames)
        configs = [c for c in volc.conns if c.config_at is not None]
        assert len(configs) == 2, "原来那条 + 重送一次，不再多"
        events = [e["event"] for e in logs]
        assert events.count("音频没送到火山，用一条新连接把这句整段重送一次") == 1
        assert ledger.seconds == pytest.approx(2.0), "计费最多两遍"

    async def test_no_resend_when_the_budget_is_spent(self, volc):
        volc.plan = lambda no: ConnPlan(stall_after_config=True, idle_timeout=0.3)

        class Ledger:
            blocked = False

            def asr_blocked(self):
                return self.blocked

            def add_asr_seconds(self, s):
                self.blocked = True  # 这一句一送就到上限

        async with _app_session(usage=Ledger()) as asr:
            await _say_like_the_session(asr, _speech(0.5))
        assert len([c for c in volc.conns if c.config_at is not None]) == 1


class TestSpareRace:
    async def test_a_slow_spare_does_not_hold_the_request(self, volc):
        """备用连接还在握（慢）：另握一条，谁先好用谁；备用连接握完留着给下一句。"""
        volc.plan = lambda no: ConnPlan(handshake_delay=1.0 if no == 1 else 0.05)
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await asyncio.sleep(0.05)
            started = asyncio.get_running_loop().time()
            await asr.begin_utterance()
            took = asyncio.get_running_loop().time() - started
            assert took < 0.5, f"没干等那条慢的备用连接（用了 {took:.2f} 秒）"
            await asyncio.sleep(0.05)
            assert volc.conns[1].config_at is not None and volc.conns[0].config_at is None
            await asr.feed(b"\x01" * CHUNK * 2)
            await asr.end_utterance()
            await asyncio.sleep(1.1)
            assert asr._spare is not None, "慢的那条握完了，留作下一句的备用"

    async def test_a_spare_that_wins_the_race_is_used_and_the_extra_one_dropped(self, volc):
        volc.plan = lambda no: ConnPlan(handshake_delay=0.15 if no == 1 else 0.5)
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await asyncio.sleep(0.1)
            await asr.begin_utterance()
            await asyncio.sleep(0.05)
            assert volc.conns[0].config_at is not None
            await asr.feed(b"\x01" * CHUNK * 2)
            await asr.end_utterance()
        assert all(c.config_at is None for c in volc.conns[1:])

    async def test_a_spare_that_handshakes_too_slowly_is_replaced(self, volc, monkeypatch):
        monkeypatch.setattr(asr_mod, "SPARE_SLOW_HANDSHAKE", 0.2)
        volc.plan = lambda no: ConnPlan(handshake_delay=0.3 if no <= 2 else 0.0)
        async with _app_session() as asr:
            with capture_logs() as logs:
                asr.prewarm("进入会话")
                await asyncio.sleep(0.8)
            events = [e["event"] for e in logs]
            assert events.count("备用 ASR 连接握得太慢，这条路不可信，扔掉重握一次") == 1
            assert len(volc.conns) == 2, "只重握一次：第二条再慢也留着"
            assert asr._spare is not None


class TestAccounting:
    async def test_a_failed_send_is_reported_and_not_counted(self, volc):
        class Ledger:
            seconds = 0.0

            def asr_blocked(self):
                return False

            def add_asr_seconds(self, s):
                self.seconds += s

        ledger = Ledger()
        async with _app_session(usage=ledger) as asr:
            await asr.begin_utterance()
            await asr.feed(b"\x01" * CHUNK * 3)  # 送出去两片
            sent_before = asr._sent_ms
            assert sent_before == 200

            class Broken:
                async def send(self, raw):
                    raise OSError("broken pipe")

            real = asr._ws
            asr._ws = Broken()
            with capture_logs() as logs:
                ok = await asr._send_audio(b"\x01" * CHUNK, last=False)
            asr._ws = real
            await asr.abort_utterance()
        assert ok is False
        assert asr.send_failures == 1
        warn = next(e for e in logs if e["event"].startswith("ASR 音频没写进连接"))
        assert warn["log_level"] == "warning" and "broken pipe" in warn["error"]
        assert ledger.seconds == pytest.approx(0.2), "写失败的那片不记账"

    async def test_healthy_request_does_not_warn(self, volc):
        async with _app_session() as asr:
            with capture_logs() as logs:
                await _say_like_the_session(asr, _speech(0.5))
        assert not [e for e in logs if e["event"].startswith("音频没送到火山")]


class TestCloseWording:
    def test_call_mode_says_gate_closed_not_released(self):
        from test_session import ScriptedAsr, ScriptedTransport
        from test_session_call import _call_session

        session = _call_session(ScriptedTransport(), asr=ScriptedAsr())
        assert session._closed_word == "松手后"
        session._call_active, session._call_ptt = True, False
        assert session._closed_word == "门关后", "持续通话里是门关了，不是松手"
        session._call_ptt = True
        assert session._closed_word == "松手后"
