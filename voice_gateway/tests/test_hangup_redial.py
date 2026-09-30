"""播报念到一半挂断 → 立刻重拨（2026-09-30 问题 2）。

用户原话：「在听播报的时候挂断并再次打进去会导致音频冲突，需要根据交互补齐测试
用例并修复」。

真机证据（网关 UTC / iPhone 本地时间，手机钟快约 2 秒）：

- 05:38:13 用户说完「帮我看一下当前磁盘有哪些文件？」随即挂断；网关在**挂断之后**
  才把这句派出去，回话「收到，我这就去办……」照样往手机推。13:38:15 手机在普通播放
  里响起这句；13:38:16 用户重拨，这句没播完的 7 段被当成「响铃期间攒下的音频」补进
  了新通话，和新通话的「在呢，你说。」叠在一起，随后通话专用播放引擎 1.5 秒一帧没
  播出（改走 WAV 兜底）。
- 05:38:56 挂断那一刻门里录的是 agent 刚念完的「汇报完毕。」（WAV 兜底播得比网关
  估计的晚），挂断后收尾，没过回声兜底就被派成了一条指令。
- 以前挂断时正在念的汇报会被推完、然后销账——用户没听完，这条就丢了。

规则：挂断 = 当场撤回正在念的（say_abort）、排着的属于这通电话的不念；挂断时说到
一半的那句照常派出去但回话不念、照样过回声兜底；念到一半的汇报不销账、不马上重念
也不转响铃，重拨进来当场从头念，一直没回来冷却过了照常送。
"""

from __future__ import annotations

import asyncio

from test_announcer import FakeTasks, _item
from test_session import ScriptedAsr
from test_session_call import QUIET, VOICE, FakeCallVad, _settle
from test_stale_report import LongTts, Timeline, TimelineTransport, _until
from test_ws_server import FakeServerConn
from test_ws_server import FakeTasks as WsFakeTasks

from voice_gateway.announcer import AnnouncementDispatcher
from voice_gateway.asr import Transcript
from voice_gateway.notifier import ReportCutByHangup
from voice_gateway.session import REPORT_CUT
from voice_gateway.taskclient import PendingAnnouncement
from voice_gateway.transport import AudioIn, CallEnd, CallStart
from voice_gateway.ws_server import AppClient, WsConnection

from test_session import _session


def _call(tl: Timeline, *, tts=None, responder=None, started=None, **kw):
    conn = TimelineTransport(tl)
    asr = ScriptedAsr()
    extra = {}
    if responder is not None:
        extra["responder"] = responder
    s = _session(
        conn,
        asr=asr,
        tts=tts or LongTts(long_frames=400, short_frames=4),
        vad=None,
        greeting="",
        ptt_endpoint_seconds=0.01,
        call_vad_factory=FakeCallVad,
        call_greeting="好，在呢，你说。",
        call_hangover_ms=100,
        call_preroll_ms=60,
        call_unmute_guard_ms=0,
        on_call_started=(lambda: started.append(1)) if started is not None else None,
        **tl.hooks(),
        **extra,
        **kw,
    )
    s.player._frame_ms = 2
    return s, conn, asr


def _frames_after(tl: Timeline, marker: tuple) -> list[tuple]:
    idx = tl.items.index(marker)
    return tl.items[idx + 1 :]


class TestHangUpMidReport:
    async def test_report_stops_at_once_is_not_settled_and_redial_reads_it_again(self):
        """念汇报 → 挂断 → 立刻重拨：旧的一帧不再推、没销账；新通话先应一声，干净开始。"""
        tl, started = Timeline(), []
        s, conn, _ = _call(tl, started=started)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)

        marked: list[str] = []

        async def mark():
            marked.append("t1")

        report = asyncio.create_task(s.report("磁盘占用的汇报，很长很长。 汇报完毕。", mark))
        await _until(lambda: tl.kinds().count("frame") >= 20)
        conn.push(CallEnd())  # 念到一半挂断
        result = await asyncio.wait_for(report, 1.0)
        assert result == REPORT_CUT
        assert marked == [], "没听完不能销账"
        kinds = tl.kinds()
        abort_at = kinds.index("say_abort")
        assert ("say_abort", "挂断了") in tl.items
        assert kinds[abort_at + 1] == "say_end", "say_abort 紧跟在这句的 say_end 前面"
        frames_before = kinds[:abort_at].count("frame")
        assert frames_before < 400, "当场停，不把整句推完"

        # 立刻重拨
        mark_idx = len(tl.items)
        conn.push(CallStart(greet=True))
        await _until(lambda: ("say_end",) in tl.items[mark_idx:])
        after = tl.items[mark_idx:]
        assert started == [1, 1], "每次进入持续通话都戳分发器（重拨时接着念那条汇报）"
        first_say = next(item for item in after if item[0] == "say_start")
        assert first_say == ("say_start", "好，在呢，你说。"), "新通话从干净状态开始：先应一声"
        assert all(item[0] != "frame" for item in after[: after.index(first_say)]), (
            "新通话开始之后、问候语之前，旧通话的音频一帧都不许推"
        )
        conn.close()
        await run

    async def test_play_report_raises_cut_and_leaves_it_unsettled(self):
        """ws 那一层：念到一半挂断 → ReportCutByHangup（不是合成失败），没销账。"""
        tl = Timeline()
        s, conn, _ = _call(tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)

        tasks = WsFakeTasks()
        client = AppClient(WsConnection(FakeServerConn()), tasks)
        client.report_tracker = s
        client.on_report = s.report
        item = PendingAnnouncement(
            task_id="t9", status="done", announcement="很长的汇报。", instruction="看磁盘", agent_session_id=None
        )

        async def hang_up_midway():
            await _until(lambda: tl.kinds().count("frame") >= 10)
            conn.push(CallEnd())

        hanger = asyncio.create_task(hang_up_midway())
        try:
            await client.play_report(item)
        except ReportCutByHangup as exc:
            assert exc.item is item
        else:
            raise AssertionError("该抛 ReportCutByHangup")
        await hanger
        assert tasks.marked == []
        conn.close()
        await run


class TestHangUpMidSentence:
    async def test_words_said_before_hanging_up_are_dispatched_but_the_reply_is_silent(self):
        """说完一句随即挂断（真机 05:38:13）：话照样派出去，「收到，我这就去办」不念。"""
        tl = Timeline()
        asked: list[str] = []

        async def responder(text):
            asked.append(text)
            return "收到，我这就去办，完成之后回拨给你。"

        s, conn, asr = _call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        for pcm in [VOICE] * 5:
            conn.push(AudioIn(pcm))
        await _settle(30)
        assert asr.utterance_open
        conn.push(CallEnd())  # 说到一半（还没停顿够）就挂了
        await _settle(30)
        asr.push(Transcript(text="帮我看一下当前磁盘有哪些文件？", definite=True))
        await _until(lambda: asked)
        await asyncio.sleep(0.05)
        assert asked == ["帮我看一下当前磁盘有哪些文件？"], "说过的话不白说"
        assert not any(item[0] == "say_start" for item in tl.items), "挂断之后回话不念"
        assert not any(item[0] == "frame" for item in tl.items)
        conn.close()
        await run

    async def test_echo_heard_at_hang_up_is_still_dropped(self):
        """挂断那一刻门里录的是 agent 刚念的「汇报完毕。」：收尾之后照样过回声兜底。"""
        tl = Timeline()
        asked: list[str] = []

        async def responder(text):
            asked.append(text)
            return "收到。"

        s, conn, asr = _call(tl, responder=responder, tts=LongTts(long_frames=5, short_frames=5))
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        await s.say("文件都看过了。 汇报完毕。")
        await _settle(10)
        for pcm in [VOICE] * 5:
            conn.push(AudioIn(pcm))
        await _settle(30)
        conn.push(CallEnd())
        await _settle(30)
        asr.push(Transcript(text="汇报完毕。", definite=True))
        await asyncio.sleep(0.1)
        assert asked == [], "agent 自己念的话不许派成指令"
        conn.close()
        await run


class TestQueuedSpeechOfAnEndedCall:
    async def test_a_reply_queued_behind_the_report_is_dropped_on_hang_up(self):
        tl = Timeline()
        s, conn, _ = _call(tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        long = asyncio.create_task(s.say("一段很长很长的回话。"))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        queued = asyncio.create_task(s.say("好，排在后面的这一句。"))
        await _settle(5)
        conn.push(CallEnd())
        await asyncio.wait_for(asyncio.gather(long, queued), 1.0)
        starts = [item[1] for item in tl.items if item[0] == "say_start"]
        assert starts == ["一段很长很长的回话。"], "挂断之后，排着的那句不念"
        conn.close()
        await run


class CuttingChannel:
    """假装是 WS 通道：第一次念到一半挂断，之后念成。"""

    name = "ws"

    def __init__(self, tasks: FakeTasks, outcomes: list[str]) -> None:
        self._tasks = tasks
        self.outcomes = list(outcomes)
        self.tries: list[str] = []

    async def ready(self) -> bool:
        return True

    def wants(self, item) -> bool:
        return True

    async def notify(self, item) -> bool:
        self.tries.append(item.task_id)
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if outcome == "cut":
            raise ReportCutByHangup(item)
        await self._tasks.mark_announced(item.task_id, status=item.status)
        return True


class TestDispatcherKeepsItForTheNextCall:
    def _dispatcher(self, tasks, channel, in_call: dict, cooldown: float = 120.0):
        return AnnouncementDispatcher(
            tasks,
            [channel],
            owner="app",
            cooldown=cooldown,
            preempt=lambda _item: in_call["on"],
        )

    async def test_redial_reads_it_at_once(self):
        tasks = FakeTasks([_item("t1")])
        channel = CuttingChannel(tasks, ["cut", "ok"])
        in_call = {"on": True}
        dispatcher = self._dispatcher(tasks, channel, in_call)

        assert await dispatcher.run_once() == 0  # 念到一半挂断
        assert tasks.marked == [], "没听完不销账"
        in_call["on"] = False
        assert await dispatcher.run_once() == 0
        assert channel.tries == ["t1"], "挂断了、没人在通话里：不马上重念、不响铃"
        in_call["on"] = True  # 重拨进来
        assert await dispatcher.run_once() == 1
        assert channel.tries == ["t1", "t1"], "重拨进来当场接着念，不等 120 秒冷却"
        assert tasks.marked == ["t1"]

    async def test_nobody_comes_back_then_it_is_delivered_normally(self):
        tasks = FakeTasks([_item("t1")])
        channel = CuttingChannel(tasks, ["cut", "ok"])
        in_call = {"on": True}
        dispatcher = self._dispatcher(tasks, channel, in_call, cooldown=0.05)
        await dispatcher.run_once()
        in_call["on"] = False
        await asyncio.sleep(0.08)  # 冷却过了
        assert await dispatcher.run_once() == 1, "一直没人打回来：冷却过了照常送（响铃 / Bark）"
        assert tasks.marked == ["t1"]

    async def test_a_settled_or_changed_report_is_forgotten(self):
        tasks = FakeTasks([_item("t1")])
        channel = CuttingChannel(tasks, ["cut"])
        dispatcher = self._dispatcher(tasks, channel, {"on": True})
        await dispatcher.run_once()
        tasks.pending.clear()
        await dispatcher.run_once()
        assert dispatcher._held_for_call == {}
