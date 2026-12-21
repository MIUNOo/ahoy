# SPDX-License-Identifier: AGPL-3.0-only
"""批准之后等汇报：门什么时候关、什么时候开（2026-09-29）。

真机日志：

- 12:33:36 汇报开始合成，TTS 首包等了 10.6 秒；以前节拍器在等首包之前就起了，
  首包一到就把落下的 10 秒「追」了出去——12 秒的汇报 1.5 秒推完，网关报了
  「在听你说」、门开了，手机才开始放汇报；门里录进了汇报结尾的「汇报完毕。」，
  当成新指令派了出去。
- 同一段里「等的那条汇报没来，放开」在汇报**正在念**的时候打出来（done 类汇报
  从没被登记成「来了」）。

要守住的：

1. 汇报被认领之后，首包慢多少秒门都关着，状态栏不经过 ``listening``，直到念完
   （含手机那头还没播完的估计）再加回声保护期；
2. 半双工最高优先：正在播的时候「等汇报」计时到点，门照样关着；
3. 汇报根本不来：到点正常放开；
4. 合成失败：记日志、按规则放开——不是靠一个和播放无关的计时器；
5. 回声兜底：刚念过的话（固定句、子串、只差标点）不派发，用户真正的短回答不误伤。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from test_session import FakeTts, ScriptedAsr
from test_session_call import QUIET, VOICE, FakeCallVad, _settle
from test_stale_report import Timeline, TimelineTransport, _until
from test_ws_server import FakeServerConn, FakeTasks

from voice_gateway.asr import Transcript
from voice_gateway import audio
from voice_gateway.audio import Player
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.notifier import ReportSpeechFailed
from voice_gateway.echo_guard import RecentSpeech, normalize
from voice_gateway.session import CallSession
from voice_gateway.taskclient import PendingAnnouncement
from voice_gateway.transport import AudioIn, CallStart
from voice_gateway.tts import TtsUnavailable
from voice_gateway.ws_server import AppClient, WsConnection

from test_session import _session

DONE = "我只能看你授权给我的 Projects 文件夹。"


class SlowFirstByteTts(FakeTts):
    """首包拖 ``delay`` 秒，之后每帧照常。``fail`` = 拖完直接合成失败。"""

    def __init__(self, delay: float, frames: int = 20, *, fail: bool = False) -> None:
        super().__init__(frames_per_call=frames)
        self.delay = delay
        self.fail = fail

    async def synthesize(self, text: str):
        self.spoken.append(text)
        await asyncio.sleep(self.delay)
        if self.fail:
            raise TtsUnavailable("等待合成音频超时")
        for _ in range(self._frames):
            yield b"\x33" * BYTES_PER_FRAME
            await asyncio.sleep(0)


class LongTts(FakeTts):
    def __init__(self, frames: int = 400) -> None:
        super().__init__(frames_per_call=frames)


def _call(tl: Timeline, agent: dict, tts, *, guard_ms: int = 60, frame_ms: int = 2, **kw):
    conn = TimelineTransport(tl)
    asr = ScriptedAsr()
    session = _session(
        conn,
        asr=asr,
        tts=tts,
        vad=None,
        greeting="",
        ptt_endpoint_seconds=0.01,
        call_vad_factory=FakeCallVad,
        call_greeting="",
        call_hangover_ms=100,
        call_preroll_ms=60,
        call_unmute_guard_ms=guard_ms,
        agent_state=lambda: agent["status"],
        **tl.hooks(),
        **kw,
    )
    session.player._frame_ms = frame_ms
    return session, conn, asr


def _client(session: CallSession) -> AppClient:
    client = AppClient(WsConnection(FakeServerConn()), FakeTasks())
    client.report_tracker = session
    client.on_report = session.report
    client.agent_session_id = "s1"
    return client


def _done(task_id: str = "t1", text: str = DONE) -> PendingAnnouncement:
    return PendingAnnouncement(
        task_id=task_id, status="done", announcement=text, instruction="看磁盘", agent_session_id="s1"
    )


async def _poke_voice(conn, n: int = 12) -> None:
    """往上行灌一段「人声」——门要是开着，就会开一条识别请求。"""
    for _ in range(n):
        conn.push(AudioIn(VOICE))
    await _settle(60)


def _gate_closed(session: CallSession) -> bool:
    return session._agent_speaking()


class TestSlowFirstByte:
    async def test_first_byte_after_the_expect_window_keeps_the_gate_shut(self):
        """首包比「等汇报」的计时还晚：门不开，状态栏不经过 listening。"""
        tl, agent = Timeline(), {"status": "running"}
        tts = SlowFirstByteTts(delay=0.25, frames=40)
        session, conn, asr = _call(tl, agent, tts)
        client = _client(session)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()

        # task 事件：有汇报要念（计时 0.05 秒，远短于首包的 0.25 秒）
        await session.expect_report("t1", within=0.05)
        agent["status"] = "idle"
        await session.agent_state_changed()
        play = asyncio.create_task(client.play_report(_done()))

        # 计时到点、首包还没来：门关着，状态「在说」
        await asyncio.sleep(0.12)
        assert not tl.kinds().count("frame"), "首包还没来"
        assert _gate_closed(session)
        assert tl.phases()[-1] == "speaking"
        await _poke_voice(conn)
        assert asr.utterances == 0, "首包慢不能让门打开"

        await play
        # 念完了：手机那头估计还在播、再加回声保护期，门照样关
        assert _gate_closed(session)
        await _poke_voice(conn)
        assert asr.utterances == 0

        await _until(lambda: not _gate_closed(session))
        await _until(lambda: tl.phases()[-1] != "speaking")
        phases = tl.phases()
        first_think = phases.index("thinking")
        assert "listening" not in phases[first_think:-1], f"中途闪了「在听」：{phases}"
        assert phases[-1] == "listening"
        # 现在门才开
        conn.push(AudioIn(QUIET))
        await _poke_voice(conn)
        assert asr.utterances == 1
        conn.close()
        await run

    async def test_pacer_does_not_burst_after_a_slow_first_byte(self, monkeypatch):
        """首包慢了，推帧仍按实时走：推完的时刻 ≈ 手机播完的时刻。

        这条测的是「没有把首包等掉的那 0.2 秒一口气补出去」（那样估计的剩余会接近 0.2 秒）。
        以前用真时钟量，机器中途卡一下（CI 上 Windows、Linux 都见过 50~100 毫秒）也会让
        估计的剩余变大——那是如实的估计，不是这条要抓的毛病。所以 ``audio`` 模块的时钟和
        ``sleep`` 换成假的：只有睡了才走时，结果每次都一样，和机器快慢无关。
        """

        class Clock:
            def __init__(self):
                self.now = 1000.0

            def monotonic(self) -> float:
                return self.now

            async def sleep(self, delay: float) -> None:
                self.now += max(delay, 0.0)
                await asyncio.sleep(0)

        clock = Clock()
        monkeypatch.setattr(audio, "time", SimpleNamespace(monotonic=clock.monotonic))
        monkeypatch.setattr(
            audio, "asyncio", SimpleNamespace(sleep=clock.sleep, Event=asyncio.Event)
        )

        class Sink:
            def __init__(self):
                self.at: list[float] = []

            async def send_frame(self, pcm):
                self.at.append(clock.monotonic())

        async def chunks():
            await clock.sleep(0.2)  # TTS 首包慢 0.2 秒
            for _ in range(20):
                yield b"\x33" * BYTES_PER_FRAME

        sink = Sink()
        player = Player(sink, frame_ms=10)
        await player.play_stream(chunks())
        assert sink.at[0] == pytest.approx(1000.2), "第一帧该在首包到的那一刻推"
        span = sink.at[-1] - sink.at[0]
        # 20 帧按 10ms 一帧推：第一帧到最后一帧隔 19 帧
        assert span == pytest.approx(0.19), f"20 帧 × 10ms 一口气推完了（{span:.3f}s）"
        # 推完那一刻手机也差不多播完：剩下的不超过一帧
        assert player.playout_remaining() <= 0.01 + 1e-9


class TestHalfDuplexWins:
    async def test_expect_timeout_while_playing_keeps_the_gate_shut(self):
        """播放中「等汇报」计时到点：门仍然关着（12:34:24 那一行）。"""
        tl, agent = Timeline(), {"status": "idle"}
        session, conn, asr = _call(tl, agent, LongTts(frames=400))
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        saying = asyncio.create_task(session.say("一句要念很久的话。"))
        await _until(lambda: tl.kinds().count("frame") >= 3)
        await session.expect_report("t9", within=0.02)
        await asyncio.sleep(0.08)
        assert "t9" not in session._expected_reports, "计时已经到点"
        assert session.player.is_playing
        assert _gate_closed(session), "播放中门绝不开"
        assert tl.phases()[-1] == "speaking"
        await _poke_voice(conn)
        assert asr.utterances == 0
        session.player.interrupt()
        await saying
        conn.close()
        await run

    async def test_release_never_opens_a_gate_that_other_rules_keep_shut(self):
        """放开只撤掉「等汇报」这一条理由：任务在跑，门照样关。"""
        tl, agent = Timeline(), {"status": "running"}
        session, conn, asr = _call(tl, agent, FakeTts(), guard_ms=0)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        await session.expect_report("t9", within=0.02)
        await asyncio.sleep(0.06)
        await _poke_voice(conn)
        assert asr.utterances == 0
        assert tl.phases()[-1] == "working"
        conn.close()
        await run


class TestNoReport:
    async def test_report_that_never_comes_lets_go_after_the_window(self):
        tl, agent = Timeline(), {"status": "idle"}
        session, conn, asr = _call(tl, agent, FakeTts(), guard_ms=0)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        await session.expect_report("t9", within=0.05)
        await _poke_voice(conn)
        assert asr.utterances == 0, "保持期内门关着"
        assert tl.phases()[-1] == "thinking"
        await asyncio.sleep(0.1)
        assert tl.phases()[-1] == "listening"
        conn.push(AudioIn(QUIET))
        await _poke_voice(conn)
        assert asr.utterances == 1, "等不来就放开"
        conn.close()
        await run


class TestSynthesisFails:
    async def test_failure_releases_through_the_report_not_a_timer(self):
        tl, agent = Timeline(), {"status": "idle"}
        tts = SlowFirstByteTts(delay=0.15, fail=True)
        session, conn, asr = _call(tl, agent, tts, guard_ms=0)
        client = _client(session)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        await session.expect_report("t1", within=0.03)
        play = asyncio.create_task(client.play_report(_done()))
        await asyncio.sleep(0.08)
        # 计时早到点了，合成还在挣扎：门关着
        assert _gate_closed(session)
        await _poke_voice(conn)
        assert asr.utterances == 0
        # 合成彻底失败（2026-09-29 第七轮）：不销账，交给分发器重念。
        with pytest.raises(ReportSpeechFailed):
            await play
        assert client._tasks.marked == []
        await _until(lambda: not _gate_closed(session))
        assert session._claimed_reports == {}
        assert ("say_end",) in tl.items, "失败也要把这一句收尾（App 的气泡要关）"
        await _until(lambda: tl.phases()[-1] == "listening")
        conn.push(AudioIn(QUIET))
        await _poke_voice(conn)
        assert asr.utterances == 1
        conn.close()
        await run


class TestEchoGuardRules:
    def _recent(self, *texts: str, ended: float = 100.0) -> RecentSpeech:
        recent = RecentSpeech()
        for text in texts:
            RecentSpeech.finished(recent.started(text), ended)
        return recent

    def test_normalize_drops_punctuation_and_width(self):
        assert normalize("汇报完毕。") == normalize("汇报完毕") == normalize(" 汇报，完毕！")
        assert normalize("ＯＫ，好的") == "ok好的"

    def test_fixed_phrases(self):
        for fixed in ("汇报完毕。", "在呢，你说。", "好，批准了，继续干活。", "收到，我这就去办，完成之后回拨给你。"):
            recent = self._recent(fixed)
            heard = fixed.replace("，", "").replace("。", "")
            assert recent.match(heard, onset=100.5, now=101.0) is not None, fixed

    def test_report_tail_is_a_clause(self):
        recent = self._recent("我只能看 Projects 文件夹，大头都在外面。汇报完毕。")
        hit = recent.match("汇报完毕。", onset=108.0, now=109.0)
        assert hit is not None and hit.rule == "是其中一个分句"

    def test_substring_right_after_it_ended(self):
        recent = self._recent("磁盘还剩三百六十五 GB 可用，空间很充裕。")
        assert recent.match("空间很充裕", onset=100.8, now=101.5) is not None
        assert recent.match("剩三百六十五", onset=100.8, now=101.5) is not None

    def test_substring_said_later_is_the_user(self):
        recent = self._recent("要不要我把那几个大文件删掉，你决定。")
        assert recent.match("把那几个大文件删掉", onset=104.0, now=105.5) is None

    def test_asr_typo_still_counts(self):
        recent = self._recent("收到，我这就去办，完成之后回拨给你。")
        assert recent.match("收到我这就去半完成之后回拨给你", onset=101.0, now=102.0) is not None

    def test_short_answers_are_not_eaten(self):
        recent = self._recent("好的，那这件事就先到这里，我什么都没改。汇报完毕。")
        for short in ("好的", "嗯", "可以", "好"):
            assert recent.match(short, onset=100.3, now=101.0) is None, short

    def test_more_than_what_was_said_is_not_echo(self):
        recent = self._recent("汇报完毕。")
        assert recent.match("汇报完毕，帮我再看一下下载目录", onset=100.3, now=102.0) is None

    def test_outside_the_window(self):
        recent = self._recent("在呢，你说。")
        assert recent.match("在呢你说", onset=112.0, now=113.0) is None


class TestEchoGuardInACall:
    async def _after_report(self, heard: str):
        tl, agent = Timeline(), {"status": "idle"}
        notices: list[str] = []

        async def notice(message):
            notices.append(message)

        tts = FakeTts(frames_per_call=4)
        session, conn, asr = _call(tl, agent, tts, guard_ms=0, on_notice=notice)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        await session.say("你的磁盘还剩三百六十五 GB。汇报完毕。")
        await asyncio.sleep(0.02)
        conn.push(AudioIn(QUIET))
        for pcm in [VOICE] * 3 + [QUIET] * 5:
            conn.push(AudioIn(pcm))
        await _settle(100)
        asr.push(Transcript(text=heard, definite=True))
        await asyncio.sleep(0.05)
        conn.close()
        await run
        return tts.spoken, notices

    async def test_echo_of_the_report_tail_is_dropped(self):
        spoken, notices = await self._after_report("汇报完毕。")
        assert spoken == ["你的磁盘还剩三百六十五 GB。汇报完毕。"], "没派发，也没回「收到」"
        assert notices and "回声" in notices[0]

    async def test_a_real_command_goes_through(self):
        spoken, notices = await self._after_report("帮我看看下载目录")
        assert spoken[-1] == "我听到你说：帮我看看下载目录"
        assert notices == []

    async def test_short_answer_goes_through(self):
        spoken, _ = await self._after_report("好的")
        assert spoken[-1] == "我听到你说：好的"
