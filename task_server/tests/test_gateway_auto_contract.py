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
