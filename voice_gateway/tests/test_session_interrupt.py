# SPDX-License-Identifier: AGPL-3.0-only
"""agent 干活时关语音，按住才能打断（2026-09-28）。

- 持续通话里任务在跑 → 门关着：有人说话也不开 ASR、不花钱；
- 任务在等你（waiting）→ 门**也关着**（2026-09-28 晚改）：决定只认按键，
  状态栏 phase = waiting；
- ``talk_interrupt``：停掉当前任务（后台调 on_interrupt）→ 停 TTS → 绕过门开一条
  ASR 请求；松开 ``talk_end`` 收尾，说的话照常派出去；
- agent 闲着时收到 ``talk_interrupt`` 只当按住说话，不发取消。
"""

from __future__ import annotations

import asyncio

from test_session import ScriptedAsr, ScriptedTransport
from test_session_call import QUIET, VOICE, SlowTts, _call_session, _settle

from voice_gateway.asr import Transcript
from voice_gateway.transport import AudioIn, CallStart, TalkEnd, TalkInterrupt


class _Agent:
    def __init__(self, state: str | None = "idle") -> None:
        self.state = state
        self.interrupts = 0

    def probe(self) -> str | None:
        return self.state

    async def interrupt(self) -> None:
        self.interrupts += 1
        self.state = "idle"


def _wired(conn, *, asr, agent: _Agent, **kw):
    return _call_session(
        conn, asr=asr, agent_state=agent.probe, on_interrupt=agent.interrupt, **kw
    )


class TestGateFollowsTheAgent:
    async def test_running_agent_keeps_the_gate_shut(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _Agent("running")
        states: list = []
        session = _wired(conn, asr=asr, agent=agent, states=states)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(40):
            conn.push(AudioIn(VOICE))
        await _settle(200)
        assert asr.utterances == 0, "agent 在干活：旁边的说话不当指令、不花钱"
        assert asr.fed == []
        assert states[-1] == (True, "working")
        conn.close()
        await run

    async def test_waiting_agent_keeps_the_gate_shut_too(self):
        """真机：等批准时说的「批准。」被当成新指令派出去、排在后面。现在门关着。"""
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _Agent("waiting")
        states: list = []
        session = _wired(conn, asr=asr, agent=agent, states=states)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for pcm in [VOICE] * 40 + [QUIET] * 5:
            conn.push(AudioIn(pcm))
        await _settle(200)
        assert asr.utterances == 0, "等你批准时说话不开 ASR、不派活"
        assert asr.fed == []
        assert states[-1] == (True, "waiting"), "状态栏：等你批准 · 按 1 批准 2 拒绝"
        conn.close()
        await run

    async def test_gate_reopens_once_the_decision_is_made(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _Agent("waiting")
        states: list = []
        session = _wired(conn, asr=asr, agent=agent, states=states)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle(20)
        assert states[-1] == (True, "waiting")
        agent.state = "idle"
        await session.agent_state_changed()
        assert states[-1] == (True, "listening")
        for pcm in [VOICE] * 4 + [QUIET] * 5:
            conn.push(AudioIn(pcm))
        await _settle(200)
        assert asr.utterances == 1
        conn.close()
        await run

    async def test_gate_closes_once_the_agent_resumes(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _Agent("idle")
        states: list = []
        session = _wired(conn, asr=asr, agent=agent, states=states)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle(20)
        assert states[-1] == (True, "listening")
        agent.state = "running"
        await session.agent_state_changed()
        assert states[-1] == (True, "working")
        for _ in range(20):
            conn.push(AudioIn(VOICE))
        await _settle(100)
        assert asr.utterances == 0
        conn.close()
        await run


class TestTalkInterruptInCall:
    async def test_interrupt_cancels_stops_speech_and_listens(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _Agent("running")
        tts = SlowTts()
        session = _wired(conn, asr=asr, agent=agent, tts=tts)
        session.player._frame_ms = 5
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=True))
        await asyncio.sleep(0.02)
        assert session.player.is_playing

        conn.push(TalkInterrupt())
        for _ in range(5):
            conn.push(AudioIn(VOICE))
        await _settle(100)
        assert agent.interrupts == 1, "停掉当前任务"
        assert not session.player.is_playing, "停掉正在念的"
        assert asr.utterances == 1, "绕过门，按住说话式地开一条请求"
        assert len(b"".join(asr.fed)) == 5 * len(VOICE)

        conn.push(TalkEnd())
        await _settle(50)
        assert not asr.utterance_open
        asr.push(Transcript(text="改成用 Go 写", definite=True))
        await asyncio.sleep(0.1)
        assert "我听到你说：改成用 Go 写" in tts.spoken
        conn.close()
        await run

    async def test_idle_agent_is_not_cancelled(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _Agent("idle")
        session = _wired(conn, asr=asr, agent=agent)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        conn.push(TalkInterrupt())
        for _ in range(3):
            conn.push(AudioIn(VOICE))
        await _settle(100)
        assert agent.interrupts == 0, "没有任务在跑就是普通的按住说话"
        assert asr.utterances == 1
        conn.push(TalkEnd())
        await _settle(50)
        assert not asr.utterance_open
        conn.close()
        await run

    async def test_waiting_agent_is_cancelled_too(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _Agent("waiting")
        session = _wired(conn, asr=asr, agent=agent)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        conn.push(TalkInterrupt())
        await _settle(50)
        assert agent.interrupts == 1
        conn.close()
        await run


class TestTalkInterruptOutsideCall:
    async def test_push_to_talk_interrupt_cancels_and_records(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _Agent("running")
        session = _wired(conn, asr=asr, agent=agent)
        run = asyncio.create_task(session.run())
        conn.push(TalkInterrupt())
        for _ in range(4):
            conn.push(AudioIn(VOICE))
        conn.push(TalkEnd())
        await _settle(100)
        assert agent.interrupts == 1
        assert asr.utterances == 1
        assert len(b"".join(asr.fed)) == 4 * len(VOICE)
        conn.close()
        await run


class _BrokenTaskServer(_Agent):
    """停任务时 task-server 回 404（旧进程，没有取消接口）。"""

    def __init__(self, exc: Exception) -> None:
        super().__init__("running")
        self.exc = exc

    async def interrupt(self) -> None:
        self.interrupts += 1
        raise self.exc


class TestInterruptFailureIsSaidPlainly:
    """打断要么成功，要么清楚地告诉用户为什么没成（2026-09-28 晚真机 404）。"""

    async def _notices(self, exc: Exception) -> list[str]:
        asr, conn = ScriptedAsr(), ScriptedTransport()
        agent = _BrokenTaskServer(exc)
        notices: list[str] = []

        async def on_notice(message: str) -> None:
            notices.append(message)

        session = _wired(conn, asr=asr, agent=agent, on_notice=on_notice)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        conn.push(TalkInterrupt())
        await _settle(100)
        assert agent.interrupts == 1
        conn.close()
        await run
        return notices

    async def test_404_says_the_task_server_needs_a_restart(self):
        from voice_gateway.taskclient import INTERRUPT_NEEDS_RESTART, TaskServerError

        notices = await self._notices(
            TaskServerError("POST /sessions/x/cancel 返回 404", status_code=404)
        )
        assert notices == [INTERRUPT_NEEDS_RESTART]
        assert "任务服务需要重启" in notices[0] and "Mac 控制台" in notices[0]

    async def test_other_failures_get_a_generic_reason(self):
        from voice_gateway.taskclient import INTERRUPT_FAILED, TaskServerError

        notices = await self._notices(TaskServerError("返回 500", status_code=500))
        assert notices == [INTERRUPT_FAILED]
        assert "404" not in notices[0] and "POST" not in notices[0], "不把英文原文交给用户"


class TestInterruptFailureMapping:
    def test_mapping(self):
        from voice_gateway.taskclient import (
            INTERRUPT_FAILED,
            INTERRUPT_NEEDS_RESTART,
            INTERRUPT_UNREACHABLE,
            TaskServerError,
            interrupt_failure_message,
        )

        assert interrupt_failure_message(TaskServerError("x", status_code=404)) == INTERRUPT_NEEDS_RESTART
        assert interrupt_failure_message(TaskServerError("连不上")) == INTERRUPT_UNREACHABLE
        assert interrupt_failure_message(TaskServerError("x", status_code=409)) == INTERRUPT_FAILED
        assert interrupt_failure_message(RuntimeError("boom")) == INTERRUPT_FAILED
        assert INTERRUPT_NEEDS_RESTART == "打断没成功：任务服务需要重启（在 Mac 控制台的 … 菜单里）。"
