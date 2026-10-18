# SPDX-License-Identifier: AGPL-3.0-only
"""App 会话页「自动」切换按钮的真值来源：``auto_state`` 帧（2026-09-30）。

用户原话：「我切换自动批准应该有明确的自动批准标记，现在这个标记有的时候显示
有的时候不显示，要么就把自动批准的那个按钮改成切换的按钮，按下一直处于按下状态」。

以前自动批准只在 ``call_state.auto_approve`` 里顺带报：通话外 App 根本没有这个值。
现在网关单独发 ``auto_state {enabled}``：

- 连上时一帧（``run_session`` 发完会话列表和挂着的请求之后）；
- 每次按 5 之后一帧（不管这一下切没切成、网关这头有没有抛）；
- task-server 推 ``mode`` 事件（谁切的都算）时一帧；
- 问不到真值就不发（老 task-server），App 按「不知道」显示，不编。

汇报念着的时候按 5 也当场切（``IMMEDIATE_DIGITS``），回话照样排在汇报后面念。
"""

from __future__ import annotations

import asyncio

import pytest

from voice_gateway import ws_server
from voice_gateway.session import IMMEDIATE_DIGITS
from voice_gateway.taskclient import ServerEvent, TaskServerError
from voice_gateway.ws_server import AppClient, WsConnection

from test_ws_server import FakeServerConn, FakeTasks, TestKeyFiveRefreshesTheBadge, _session


class AutoTasks(FakeTasks):
    def __init__(self, *a, enabled: bool = False, **kw) -> None:
        super().__init__(*a, **kw)
        self.enabled = enabled
        self.asked = 0
        self.broken = False

    async def auto_enabled(self) -> bool:
        self.asked += 1
        if self.broken:
            raise TaskServerError("连不上")
        return self.enabled


def _auto_frames(fake: FakeServerConn) -> list[bool]:
    return [f["enabled"] for f in fake.text_frames if f["type"] == "auto_state"]


class TestAppClient:
    async def test_send_reports_the_truth(self):
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), AutoTasks(enabled=True))
        assert await client.send_auto_state() is True
        assert fake.text_frames == [{"type": "auto_state", "enabled": True}]

    async def test_unknown_is_not_invented(self):
        fake = FakeServerConn()
        tasks = AutoTasks()
        tasks.broken = True
        client = AppClient(WsConnection(fake), tasks)
        assert await client.send_auto_state() is None
        assert fake.text_frames == []

    async def test_old_task_client_without_the_call_sends_nothing(self):
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), FakeTasks())
        assert await client.send_auto_state() is None
        assert fake.text_frames == []

    async def test_mode_event_becomes_auto_state(self):
        """别处（通话里的拨号键、别的设备、SIP）切了开关：推过来，按钮跟着变。"""
        fake = FakeServerConn()
        client = AppClient(WsConnection(fake), AutoTasks())
        await client.deliver(ServerEvent(seq=1, type="mode", data={"auto_approve": True, "plan": False}))
        await client.deliver(ServerEvent(seq=2, type="mode", data={"auto_approve": False, "plan": True}))
        assert _auto_frames(fake) == [True, False]


class TestRunSession:
    """``run_session`` 的整条线：连上一帧、每按一次 5 一帧，失败了也发真值。"""

    @staticmethod
    def _router_that_toggles(tasks: AutoTasks, *, fail_on: set[int] = frozenset()):
        presses = {"n": 0}

        class Router:
            def __init__(self, *a, **kw):
                self.agent_session_id = None
                self.on_agent_session = None

            def take_decision(self):
                return None

            async def arm(self):
                return 0

            async def handle_dtmf(self, digit):
                presses["n"] += 1
                if presses["n"] in fail_on:
                    # 2026-09-30 真机那种：服务端其实没切 / 网关解析回执炸了
                    raise TypeError("回执解析炸了")
                tasks.enabled = not tasks.enabled
                return "好，自动批准已关闭。" if not tasks.enabled else "自动批准已打开。"

        return Router

    async def test_connect_then_rapid_presses(self, monkeypatch):
        tasks = AutoTasks([_session("s1")])
        fake = FakeServerConn()
        TestKeyFiveRefreshesTheBadge._wire(monkeypatch, self._router_that_toggles(tasks, fail_on={3}))
        monkeypatch.setattr(ws_server, "TaskClient", lambda *a, **kw: tasks)
        made = {}
        inner = ws_server._make_session

        def capture(*a, **kw):
            session = inner(*a, **kw)
            made["dtmf"] = kw["dtmf_handler"]
            return session

        monkeypatch.setattr(ws_server, "_make_session", capture)
        await ws_server.run_session(WsConnection(fake))
        assert _auto_frames(fake) == [False], "连上时就该有一帧真值"

        truth_after = []
        for press in range(1, 6):
            if press == 3:
                with pytest.raises(TypeError):
                    await made["dtmf"]("5")
            else:
                await made["dtmf"]("5")
            truth_after.append(tasks.enabled)
            assert _auto_frames(fake)[-1] is tasks.enabled, f"第 {press} 下之后 App 看到的 != 服务端"
        # 第 3 下没切：真值没变，照样发了一帧（App 据此把按钮弹回去、挂横幅）
        assert truth_after == [True, False, False, True, False]
        assert len(_auto_frames(fake)) == 1 + 5

    async def test_other_keys_do_not_send_auto_state(self, monkeypatch):
        tasks = AutoTasks([_session("s1")])
        fake = FakeServerConn()
        TestKeyFiveRefreshesTheBadge._wire(monkeypatch, self._router_that_toggles(tasks))
        monkeypatch.setattr(ws_server, "TaskClient", lambda *a, **kw: tasks)
        made = {}
        inner = ws_server._make_session

        def capture(*a, **kw):
            session = inner(*a, **kw)
            made["dtmf"] = kw["dtmf_handler"]
            return session

        monkeypatch.setattr(ws_server, "_make_session", capture)
        await ws_server.run_session(WsConnection(fake))
        await made["dtmf"]("3")
        assert _auto_frames(fake) == [False]


class TestFiveIsNotDeferredDuringAReport:
    """汇报念着的时候按 5：开关当场切，回话排在汇报后面念（不押到念完才切）。"""

    def test_five_is_immediate(self):
        assert "5" in IMMEDIATE_DIGITS
        # 1/2（批准/否决）2026-10-12 补进同一张表（D1）：和 5 一样当场处理，
        # 不等汇报念完——行为见 test_speech_priority.py、test_session_report.py。
        assert {"1", "2"} <= IMMEDIATE_DIGITS
        assert "4" not in IMMEDIATE_DIGITS, "plan 切换键不在例外名单里，仍然押后"

    async def test_session_handles_five_while_reporting(self):
        from test_session_report import SlowTts, _session

        handled: list[tuple[str, int]] = []
        tts = SlowTts(frames=8)

        async def dtmf_handler(digit: str) -> str:
            handled.append((digit, len(tts.spoken)))
            return "自动批准已打开。"

        session = _session(
            tts=tts, greeting="很长的汇报。", greeting_is_report=True, dtmf_handler=dtmf_handler
        )

        async def press_midway():
            await asyncio.sleep(0)
            await session.on_dtmf("5")

        await asyncio.gather(session.run(), press_midway())
        assert handled == [("5", 1)], "开关当场切（汇报还在念：只念过 1 句）"
        assert tts.spoken == ["很长的汇报。", "自动批准已打开。"], "回话排在汇报后面，不抢通道"
