# SPDX-License-Identifier: AGPL-3.0-only
"""网关按 5 开关自动批准：真 task-server 接口 + 真网关客户端 + 真 DialogRouter。

2026-09-30 用户报「开了自动批准，再点没关掉」。实际是每按一次 5，服务端都切了，
可网关解析回执时把 FastAPI 带上的 ``session_id: null`` 当成未知参数塞进
``SpokenReply(**...)``，当场 TypeError：念「抱歉，这个按键没处理成功」、状态栏的
「自动批准已开」也不刷——关掉了看起来还开着。

网关那边的单测全用假客户端（直接返回 ``SpokenReply`` 对象），这个错从来没机会
暴露。这里把两头真的接起来：task-server 的 app 走 ASGI transport，网关的
TaskClient 原样打过去，响应字节是什么就解析什么。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from task_server.api import create_app
from task_server.store import TaskStatus

from conftest import confirm_request, wait_status

taskclient = pytest.importorskip("voice_gateway.taskclient")
dialog = pytest.importorskip("voice_gateway.dialog")


def _gateway_client(app) -> "taskclient.TaskClient":
    client = taskclient.TaskClient("http://task-server")
    client._http = httpx.AsyncClient(
        base_url="http://task-server", transport=httpx.ASGITransport(app=app)
    )
    return client


def _router(client):
    return dialog.DialogRouter(client, "app", voice_decisions=False)


class TestToggleOverTheRealWire:
    async def test_toggle_auto_parses_the_real_reply(self, store, executor):
        client = _gateway_client(create_app(store, executor))
        on = await client.toggle_auto()
        assert on.spoken.startswith("自动批准已打开")
        assert await client.auto_enabled() is True
        off = await client.toggle_auto()
        assert off.spoken.startswith("自动批准已关闭")
        assert await client.auto_enabled() is False

    async def test_toggle_plan_parses_the_real_reply(self, store, executor):
        """/plan 回的是同一个模型，同一个坑。"""
        client = _gateway_client(create_app(store, executor))
        assert (await client.toggle_plan()).spoken.startswith("plan 模式已开")
        assert (await client.toggle_plan()).spoken.startswith("plan 模式已关闭")


class TestKeyFiveAlternates:
    async def test_idle_on_off_on(self, store, executor):
        client = _gateway_client(create_app(store, executor))
        router = _router(client)
        said, states = [], []
        for _ in range(3):
            said.append(await router.handle_dtmf("5"))
            states.append(executor.auto_mode.enabled)
            assert router.take_decision() is None, "没挂着东西，开关不算决定"
        assert states == [True, False, True]
        assert said[0].startswith("自动批准已打开")
        assert said[1] == dialog.AUTO_OFF_CONFIRM
        assert said[2].startswith("自动批准已打开")

    async def test_opening_releases_the_waiting_request(self, store, executor, fake_agent, workspace):
        fake_agent.requests = [confirm_request()]
        task = store.create(instruction="干活", workdir=str(workspace / "demo"), caller_id="app")
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)

        router = _router(_gateway_client(create_app(store, executor)))
        await router.arm()
        await router.handle_dtmf("5")
        assert executor.auto_mode.enabled is True
        assert router.take_decision() == dialog.DecisionMade(None, "auto", 0)
        await run
        assert fake_agent.decisions[0].allow is True

    async def test_closing_leaves_the_waiting_request_alone(
        self, store, executor, fake_agent, workspace
    ):
        """自动批准开着、请求照样在等（比如开关是在它挂起之后才打开、没走批量放行）：
        按 5 关掉，请求原样等你按 1 / 2，不算一次决定。"""
        fake_agent.requests = [confirm_request()]
        task = store.create(instruction="干活", workdir=str(workspace / "demo"), caller_id="app")
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        executor.auto_mode.set(True)  # 绕过 /auto 的批量放行

        router = _router(_gateway_client(create_app(store, executor)))
        await router.arm()
        reply = await router.handle_dtmf("5")
        assert reply == dialog.AUTO_OFF_CONFIRM
        assert executor.auto_mode.enabled is False
        assert router.take_decision() is None
        assert store.get(task.id).status is TaskStatus.NEEDS_CONFIRM
        assert router.pending is not None and router.pending.task_id == task.id

        # 再按一次：打开，这回把它批掉
        await router.handle_dtmf("5")
        assert executor.auto_mode.enabled is True
        assert router.take_decision() == dialog.DecisionMade(None, "auto", 0)
        await run
        assert fake_agent.decisions[0].allow is True


class _FakeWs:
    """够 AppClient 用的最小 WsConnection：只记下发出去的文本帧。"""

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.peer = "test"
        self.platform = "ios"

    async def send_text(self, type_: str, **fields) -> None:
        self.frames.append({"type": type_, **fields})


def _capture_bus(executor, monkeypatch) -> list:
    """把 executor.bus.publish 的每一条都记下来（照样发出去）。"""
    seen: list = []
    publish = executor.bus.publish

    def spy(type_, data):
        event = publish(type_, data)
        seen.append(event)
        return event

    monkeypatch.setattr(executor.bus, "publish", spy)
    return seen


class TestAutoStateFollowsTheServer:
    """2026-09-30：App 会话页「自动」切换按钮——通话内外都要等于服务端真值。

    真 task-server app（ASGI）+ 真 TaskClient + 真 DialogRouter + 真 AppClient：
    按 5（和别处切开关）之后，task-server 推 ``mode`` 事件，网关翻成 ``auto_state``
    发给 App；按键那条路自己也再问一次、再发一帧。每一步都断言发出去的值 ==
    task-server 此刻的开关。
    """

    async def test_mode_event_is_published_on_every_switch(self, store, executor, monkeypatch):
        from task_server.events import EVENT_MODE

        seen = _capture_bus(executor, monkeypatch)
        client = _gateway_client(create_app(store, executor))
        await client.toggle_auto()
        await client.toggle_auto()
        await client.toggle_plan()
        modes = [e.data for e in seen if e.type == EVENT_MODE]
        assert modes == [
            {"auto_approve": True, "plan": False},
            {"auto_approve": False, "plan": False},
            {"auto_approve": False, "plan": True},
        ]

    async def test_capability_is_listed(self, store, executor):
        from task_server.api import CAPABILITIES

        assert "mode_events" in CAPABILITIES

    async def test_pressing_five_repeatedly_keeps_the_button_true(
        self, store, executor, monkeypatch
    ):
        ws_server = pytest.importorskip("voice_gateway.ws_server")
        from voice_gateway.taskclient import ServerEvent

        seen = _capture_bus(executor, monkeypatch)
        tasks = _gateway_client(create_app(store, executor))
        router = _router(tasks)
        ws = _FakeWs()
        app = ws_server.AppClient(ws, tasks)

        # 连上：先发一帧真值
        assert await app.send_auto_state() is False
        assert ws.frames[-1] == {"type": "auto_state", "enabled": False}

        # 连按 5 次（ws_server.handle_dtmf 那条路：按键 → 事件流 → 再问一次）
        for press in range(1, 6):
            before = len(seen)
            await router.handle_dtmf("5")
            for event in seen[before:]:
                await app.deliver(ServerEvent(seq=event.seq, type=event.type, data=event.data))
            await app.send_auto_state()
            truth = executor.auto_mode.enabled
            states = [f["enabled"] for f in ws.frames if f["type"] == "auto_state"]
            assert states[-1] is truth, f"第 {press} 下之后 App 看到的 != 服务端"
            assert states[-2] is truth, f"第 {press} 下的事件帧 != 服务端"
        assert executor.auto_mode.enabled is True

        # 别处（另一台设备 / SIP 电话）把它关了：这条连接没按过，按钮也要弹起
        before = len(seen)
        await _gateway_client(create_app(store, executor)).toggle_auto()
        for event in seen[before:]:
            await app.deliver(ServerEvent(seq=event.seq, type=event.type, data=event.data))
        assert ws.frames[-1] == {"type": "auto_state", "enabled": False}
        assert executor.auto_mode.enabled is False
