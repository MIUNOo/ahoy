# SPDX-License-Identifier: AGPL-3.0-only
"""ARI 与 AudioSocket 交接台的测试。"""

from __future__ import annotations

import asyncio

from voice_gateway.registry import CallContext, CallRegistry


def _ctx(call_uuid="u-1", *, direction="inbound", task_id=None, caller="1000"):
    return CallContext(
        call_uuid=call_uuid,
        channel_id="chan-1",
        caller_number=caller,
        direction=direction,
        task_id=task_id,
    )


class TestCallContext:
    def test_inbound_is_not_an_announcement(self):
        assert _ctx().is_announcement is False

    def test_outbound_with_task_is_an_announcement(self):
        assert _ctx(direction="outbound", task_id="t-1").is_announcement is True

    def test_outbound_without_task_is_not(self):
        assert _ctx(direction="outbound").is_announcement is False


class TestRegistry:
    async def test_register_then_claim(self):
        registry = CallRegistry()
        registry.register(_ctx("abc"))

        claimed = await registry.claim("abc")
        assert claimed is not None
        assert claimed.call_uuid == "abc"
        assert claimed.caller_number == "1000"

    async def test_claim_removes_the_entry(self):
        registry = CallRegistry()
        registry.register(_ctx("abc"))

        assert await registry.claim("abc") is not None
        assert await registry.claim("abc", timeout=0.05) is None
        assert len(registry) == 0

    async def test_claim_waits_for_a_late_registration(self):
        """防御偶发竞态：媒体连接先到、ARI 登记后到时不能把电话打死。"""
        registry = CallRegistry()

        async def register_later():
            await asyncio.sleep(0.05)
            registry.register(_ctx("late"))

        asyncio.create_task(register_later())
        claimed = await registry.claim("late", timeout=1.0)
        assert claimed is not None
        assert claimed.call_uuid == "late"

    async def test_unknown_uuid_times_out(self):
        registry = CallRegistry()
        assert await registry.claim("never", timeout=0.05) is None

    async def test_timed_out_waiter_is_cleaned_up(self):
        registry = CallRegistry()
        await registry.claim("ghost", timeout=0.02)
        # 等待者残留会让后续同 UUID 的登记误触发，必须清干净
        assert registry._waiters == {}

    async def test_discard_prevents_later_claim(self):
        registry = CallRegistry()
        registry.register(_ctx("abc"))
        registry.discard("abc")
        assert await registry.claim("abc", timeout=0.05) is None

    async def test_discard_of_unknown_uuid_is_safe(self):
        CallRegistry().discard("nope")

    async def test_expired_entries_are_evicted_on_next_register(self):
        registry = CallRegistry(ttl_seconds=0.01)
        registry.register(_ctx("old"))
        await asyncio.sleep(0.05)

        registry.register(_ctx("new"))
        assert len(registry) == 1
        assert await registry.claim("old", timeout=0.05) is None
        assert await registry.claim("new") is not None

    async def test_independent_calls_do_not_interfere(self):
        registry = CallRegistry()
        registry.register(_ctx("a", caller="1000"))
        registry.register(_ctx("b", caller="1001"))

        first = await registry.claim("a")
        second = await registry.claim("b")
        assert first is not None and first.caller_number == "1000"
        assert second is not None and second.caller_number == "1001"

    async def test_announcement_context_survives_the_handoff(self):
        registry = CallRegistry()
        registry.register(_ctx("out", direction="outbound", task_id="task-77"))

        claimed = await registry.claim("out")
        assert claimed is not None
        assert claimed.is_announcement is True
        assert claimed.task_id == "task-77"
