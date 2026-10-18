# SPDX-License-Identifier: AGPL-3.0-only
"""按 5 开关自动批准：同一个键按一次开、再按一次关（2026-09-30）。

用户报「开了自动批准，再点没关掉」。真因是网关解析 ``POST /auto`` 的回执时
``SpokenReply(**data)`` 撞上了服务端带的 ``session_id`` 键：服务端开关每次都切了，
网关却抛 TypeError，念「抱歉，这个按键没处理成功」，状态栏的「自动批准已开」
也不刷。这里钉住：

- HTTP 层：服务端真实形状的回执（四个键都在、值是 null）能解析；
- 路由层：各种「挂着什么」的状态下 5 都是开→关→开；关的时候念固定句、不动
  挂着的请求、不算一次决定；开的时候批掉挂着的请求；
- 关闭确认句是固定句（进 TTS 缓存）。
"""

from __future__ import annotations

import httpx
import pytest

from voice_gateway import tts_cache
from voice_gateway.dialog import (
    AUTO_OFF_CONFIRM,
    DecisionMade,
    DialogRouter,
)
from voice_gateway.taskclient import (
    PendingDecision,
    SpokenReply,
    TaskClient,
    TaskServerError,
)


def _http_client(handler) -> TaskClient:
    client = TaskClient("http://task-server")
    client._http = httpx.AsyncClient(
        base_url="http://task-server", transport=httpx.MockTransport(handler)
    )
    return client


class TestReplyParsing:
    """FastAPI 按 response_model 序列化：没填的字段也会以 null 出现。"""

    @pytest.mark.parametrize(
        ("path", "call"), [("/auto", "toggle_auto"), ("/plan", "toggle_plan")]
    )
    async def test_the_full_server_shape_parses(self, path, call):
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            return httpx.Response(
                200,
                json={"spoken": "已关闭。", "task_id": None, "status": None, "session_id": None},
            )

        reply = await getattr(_http_client(handler), call)()
        assert seen == [path]
        assert reply == SpokenReply(spoken="已关闭。")

    async def test_unknown_keys_do_not_break_it(self):
        """服务端以后再加字段，网关不该因此把按键整个判失败。"""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"spoken": "好", "enabled": True, "extra": 1})

        assert (await _http_client(handler).toggle_auto()).spoken == "好"


class Tasks:
    """一个开关 + 至多一个挂着的决定。行为照 task-server：打开时批掉挂着的，关闭时不动。"""

    def __init__(self, *, kind: str | None = None, auto: bool = False) -> None:
        self.auto = auto
        self.kind = kind
        self.toggles = 0
        self.probe_fails = False

    async def pending_decision(self):
        if self.kind is None:
            return None
        return PendingDecision(kind=self.kind, task_id="t1", prompt="要执行 rm", options=(), count=1)

    async def toggle_auto(self):
        self.toggles += 1
        self.auto = not self.auto
        if not self.auto:
            return SpokenReply(spoken="自动批准已关闭，之后需要授权时我会先问你。")
        if self.kind is not None:
            self.kind = None
            return SpokenReply(spoken="自动批准已打开，顺便把等着的 1 个任务都放行了，完成之后回拨给你。")
        return SpokenReply(spoken="自动批准已打开，之后需要授权我就直接执行，不再问你。")

    async def auto_enabled(self):
        if self.probe_fails:
            raise TaskServerError("连不上")
        return self.auto


def _router(tasks: Tasks) -> DialogRouter:
    return DialogRouter(tasks, "app", voice_decisions=False)


class TestFiveAlternates:
    @pytest.mark.parametrize("kind", [None, "confirm", "plan", "choice"])
    async def test_on_off_on_whatever_is_pending(self, kind):
        tasks = Tasks(kind=kind)
        router = _router(tasks)
        states, said = [], []
        for _ in range(3):
            said.append(await router.handle_dtmf("5"))
            states.append(tasks.auto)
        assert states == [True, False, True]
        assert tasks.toggles == 3
        assert said[1] == AUTO_OFF_CONFIRM
        assert said[0].startswith("自动批准已打开")
        assert said[2].startswith("自动批准已打开")

    async def test_starting_from_on_the_first_press_turns_it_off(self):
        tasks = Tasks(auto=True)
        router = _router(tasks)
        assert await router.handle_dtmf("5") == AUTO_OFF_CONFIRM
        assert tasks.auto is False
        await router.handle_dtmf("5")
        assert tasks.auto is True

    async def test_opening_with_a_request_waiting_is_a_decision(self):
        tasks = Tasks(kind="confirm")
        router = _router(tasks)
        await router.handle_dtmf("5")
        assert router.take_decision() == DecisionMade(None, "auto", 0)
        assert router.pending is None

    @pytest.mark.parametrize("kind", ["confirm", "plan", "choice"])
    async def test_closing_leaves_the_waiting_request_alone(self, kind):
        tasks = Tasks(kind=kind, auto=True)
        router = _router(tasks)
        assert await router.handle_dtmf("5") == AUTO_OFF_CONFIRM
        assert router.take_decision() is None, "关掉开关不是替你拍板"
        assert tasks.kind == kind
        assert router.pending is not None and router.pending.task_id == "t1"

    async def test_unknown_state_falls_back_to_the_server_sentence(self):
        """问不到开没开：照念服务端那句，不编「已关闭」，也不编一个决定。"""
        tasks = Tasks(kind="confirm")
        tasks.probe_fails = True
        router = _router(tasks)
        reply = await router.handle_dtmf("5")
        assert reply.startswith("自动批准已打开")
        assert router.take_decision() is None


class TestFixedSentence:
    def test_the_off_confirmation_is_cached(self):
        assert tts_cache.is_fixed(AUTO_OFF_CONFIRM)
