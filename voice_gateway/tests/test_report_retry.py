# SPDX-License-Identifier: AGPL-3.0-only
"""汇报合成彻底失败：不销账、有限次重念、超限放弃并发横幅（2026-09-29 第七轮）。

以前 ``_speak_opening`` 在 TTS 重连重试都失败之后照样 ``after()`` 销账，这条汇报
用户永远听不到。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from test_announcer import FakeTasks, _item
from test_ws_server import FakeServerConn

from voice_gateway.announcer import AnnouncementDispatcher
from voice_gateway.notifier import ReportSpeechFailed
from voice_gateway.session import ReportTopic
from voice_gateway.ws_server import (
    REPORT_UNSPOKEN_CODE,
    AppClient,
    WsConnection,
    report_unspoken_message,
    speech_give_up_banner,
)


class SpeakingChannel:
    """假装是通话里的 WS 通道：按脚本「念成 / 合成失败」。"""

    name = "ws"

    def __init__(self, tasks: FakeTasks, outcomes: list[bool]) -> None:
        self._tasks = tasks
        self.outcomes = list(outcomes)
        self.tries: list[str] = []

    async def ready(self) -> bool:
        return True

    def wants(self, item) -> bool:
        return True

    async def notify(self, item) -> bool:
        self.tries.append(item.task_id)
        ok = self.outcomes.pop(0) if self.outcomes else True
        if not ok:
            raise ReportSpeechFailed(item)
        await self._tasks.mark_announced(item.task_id, status=item.status)
        return True


class RecordingBark:
    name = "bark"

    def __init__(self) -> None:
        self.pushed: list[str] = []

    async def ready(self) -> bool:
        return True

    def wants(self, item) -> bool:
        return True

    async def notify(self, item) -> bool:
        self.pushed.append(item.task_id)
        return True


def _dispatcher(tasks, channel, bark=None, *, delays=(0.05, 0.1), gave_up=None):
    async def on_give_up(item):
        if gave_up is not None:
            gave_up.append(item.task_id)

    return AnnouncementDispatcher(
        tasks,
        [channel] + ([bark] if bark else []),
        owner="app",
        cooldown=120.0,
        speech_retry_delays=delays,
        on_speech_give_up=on_give_up,
    )


async def _run_until(dispatcher, predicate, limit: float = 2.0) -> None:
    """模拟 run_forever：被 poke 叫醒就再跑一轮。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("条件没有成立")
        await dispatcher.run_once()
        try:
            await asyncio.wait_for(dispatcher._wake.wait(), 0.2)
        except TimeoutError:
            pass
        dispatcher._wake.clear()


class TestRetry:
    async def test_failure_is_not_settled_and_is_retried_after_backoff(self):
        tasks = FakeTasks([_item("t1")])
        channel = SpeakingChannel(tasks, [False, True])
        bark = RecordingBark()
        dispatcher = _dispatcher(tasks, channel, bark)

        assert await dispatcher.run_once() == 0
        assert tasks.marked == [], "没念出来就不销账"
        assert bark.pushed == [], "用户就在 App 上，不转 Bark"
        # 退避没到：不重念（也不被 120 秒冷却卡两分钟）
        assert await dispatcher.run_once() == 0
        assert channel.tries == ["t1"]

        await _run_until(dispatcher, lambda: tasks.marked == ["t1"])
        assert channel.tries == ["t1", "t1"]
        assert len(tasks.claims) == 2, "重念前重新认领"

    async def test_gives_up_after_the_limit_settles_and_shows_a_banner(self):
        tasks = FakeTasks([_item("t1")])
        channel = SpeakingChannel(tasks, [False, False, False, True])
        gave_up: list[str] = []
        dispatcher = _dispatcher(tasks, channel, gave_up=gave_up)

        await _run_until(dispatcher, lambda: gave_up == ["t1"])
        assert channel.tries == ["t1"] * 3, "一次 + 两次重念，不再刷火山"
        assert tasks.marked == ["t1"], "放弃 = 不再念，销账（文字在 transcript 里）"

        tasks.pending = []  # 销了账，队列里没它了
        await dispatcher.run_once()
        assert channel.tries == ["t1"] * 3

    async def test_a_request_decided_before_the_retry_is_not_spoken(self):
        """失败后、重念前那条「要你批准」已经被决定：队列里它已经是别的状态，旧的不再念。"""
        request = _item("t1", status="needs_confirm", announcement="要批准吗？")
        tasks = FakeTasks([request])
        channel = SpeakingChannel(tasks, [False])
        gave_up: list[str] = []
        dispatcher = _dispatcher(tasks, channel, gave_up=gave_up)

        await dispatcher.run_once()
        assert channel.tries == ["t1"]
        tasks.pending = []  # 用户在屏幕上批了：task-server 那边不再挂着它
        await asyncio.sleep(0.12)
        await dispatcher.run_once()
        assert channel.tries == ["t1"]
        assert dispatcher._speech_failures == {} and dispatcher._retry_at == {}
        assert gave_up == [] and tasks.marked == []

        # 任务接着做完了：done 是新的一条，从头算，照常念
        tasks.pending = [_item("t1", status="done", announcement="做完了。")]
        await dispatcher.run_once()
        assert channel.tries == ["t1", "t1"]
        assert tasks.marked == ["t1"]

    async def test_other_exceptions_still_fall_through_to_the_next_channel(self):
        class Broken(SpeakingChannel):
            async def notify(self, item):
                raise RuntimeError("炸了")

        tasks = FakeTasks([_item("t1")])
        bark = RecordingBark()
        dispatcher = _dispatcher(tasks, Broken(tasks, []), bark)
        assert await dispatcher.run_once() == 1
        assert bark.pushed == ["t1"]


class FakeReportTasks:
    def __init__(self) -> None:
        self.marked: list[str] = []

    async def mark_announced(self, task_id, *, status=None):
        self.marked.append(task_id)

    async def get_task(self, task_id):
        return _item(task_id)


class TestPlayReport:
    async def test_tts_failure_raises_and_is_not_settled(self):
        tasks = FakeReportTasks()
        client = AppClient(WsConnection(FakeServerConn()), tasks)
        claims: list[str] = []

        class Tracker:
            async def claim_report(self, task_id):
                claims.append(f"claim {task_id}")

            async def release_report(self, task_id):
                claims.append(f"release {task_id}")

        client.report_tracker = Tracker()

        async def failing_report(script, after, *, topic: ReportTopic | None = None):
            return False

        client.on_report = failing_report
        with pytest.raises(ReportSpeechFailed):
            await client.play_report(_item("t1"))
        assert tasks.marked == []
        assert claims == ["claim t1", "release t1"], "失败也要释放认领，门按规则放开"

    async def test_banner_text_and_frame(self):
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), FakeReportTasks())
        item = _item("t1")
        await speech_give_up_banner([client], item)
        frame = json.loads(fake.sent[-1])
        assert frame["type"] == "error"
        assert frame["code"] == REPORT_UNSPOKEN_CODE
        assert frame["message"] == report_unspoken_message(item)
        assert "有一条汇报没念出来：干活" in frame["message"]

    def test_banner_title_does_not_double_the_full_stop(self):
        import dataclasses

        item = dataclasses.replace(_item("t1"), instruction="看看磁盘还剩多少。")
        assert report_unspoken_message(item).startswith("有一条汇报没念出来：看看磁盘还剩多少。文字")


class FailingTts:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.spoken: list[str] = []

    async def synthesize(self, text):
        self.spoken.append(text)
        raise self.exc
        yield b""  # pragma: no cover


class TestSpeakOpening:
    async def _report(self, tts):
        from test_stale_report import Timeline, _plain_session

        session = _plain_session(Timeline(), tts)
        marked: list[int] = []

        async def mark():
            marked.append(1)

        spoken = await session.report("活干完了。", mark)
        return spoken, marked

    async def test_tts_failure_does_not_settle(self):
        from voice_gateway.tts import TtsUnavailable

        spoken, marked = await self._report(FailingTts(TtsUnavailable("连不上")))
        assert spoken is False
        assert marked == []

    async def test_budget_cap_still_settles(self):
        """到了花费上限只出文字：那是「这句不出声」的既定行为，重念也还是被挡，照旧销账。"""
        from voice_gateway.tts_cache import TtsBudgetExceeded

        spoken, marked = await self._report(FailingTts(TtsBudgetExceeded("到上限了")))
        assert spoken is True
        assert marked == [1]
