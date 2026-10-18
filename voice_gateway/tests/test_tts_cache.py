# SPDX-License-Identifier: AGPL-3.0-only
"""TTS 固定句缓存：键、命中、被打断不落盘、尾巴切分、合成上限。"""

from __future__ import annotations

import asyncio

import pytest

from voice_gateway.__main__ import DEFAULT_GREETING
from voice_gateway.dialog import HOTKEY_HELP, REPORT_DONE, finish_report
from voice_gateway.tts_cache import (
    CALL_GREETING,
    CachedTts,
    TtsBudgetExceeded,
    cache_key,
    is_fixed,
    split_fixed,
)
from voice_gateway.usage import TTS_CAP_MESSAGE, UsageLedger


class FakeVolc:
    """假的火山合成：记下每次合成的文字，每个字吐 10 字节。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def synthesize(self, text):
        self.calls.append(text)
        for i, _ in enumerate(text):
            yield bytes([i % 250 + 1]) * 10
            await asyncio.sleep(0)


async def _collect(tts, text) -> bytes:
    out = bytearray()
    async for chunk in tts.synthesize(text):
        out.extend(chunk)
    return bytes(out)


def _tts(tmp_path, inner=None, **kw):
    return CachedTts(
        inner or FakeVolc(), tmp_path, voice="v1", speed_ratio=1.0, **kw
    )


class TestKey:
    def test_same_inputs_same_key(self):
        assert cache_key("汇报完毕。", "v", 1.0) == cache_key("汇报完毕。", "v", 1.0)

    def test_voice_changes_key(self):
        assert cache_key("汇报完毕。", "v", 1.0) != cache_key("汇报完毕。", "w", 1.0)

    def test_speed_changes_key(self):
        assert cache_key("汇报完毕。", "v", 1.0) != cache_key("汇报完毕。", "v", 1.2)

    def test_text_changes_key(self):
        assert cache_key("汇报完毕。", "v", 1.0) != cache_key("汇报完毕", "v", 1.0)


class TestWhichAreFixed:
    @pytest.mark.parametrize(
        "text",
        [
            DEFAULT_GREETING,
            CALL_GREETING,
            REPORT_DONE,
            "收到，我这就去办，完成之后回拨给你。",
            "抱歉，后台服务连不上，稍后再试。",
            # 拒绝 = 终止、等新指令（2026-09-29）；task-server 的拒绝回话也是这句
            "好，不做了，等你的新指令。",
        ],
    )
    def test_fixed(self, text):
        assert is_fixed(text)

    @pytest.mark.parametrize("text", ["改好了三个文件。", "还有 2 个等你处理。", ""])
    def test_dynamic(self, text):
        assert not is_fixed(text)

    def test_report_tail_is_split_off(self):
        assert split_fixed(finish_report("改好了三个文件。")) == [
            ("改好了三个文件。", False),
            (REPORT_DONE, True),
        ]

    def test_hotkey_help_and_report_done_both_split(self):
        text = finish_report(f"要删掉 build 目录吗？ {HOTKEY_HELP}")
        assert split_fixed(text) == [
            ("要删掉 build 目录吗？", False),
            (HOTKEY_HELP, True),
            (REPORT_DONE, True),
        ]

    def test_whole_fixed_sentence_is_one_piece(self):
        assert split_fixed(REPORT_DONE) == [(REPORT_DONE, True)]


class TestHits:
    async def test_second_time_does_not_call_volc(self, tmp_path):
        volc = FakeVolc()
        tts = _tts(tmp_path, volc)
        first = await _collect(tts, DEFAULT_GREETING)
        second = await _collect(tts, DEFAULT_GREETING)
        assert first == second and first
        assert volc.calls == [DEFAULT_GREETING]
        assert (tts.hits, tts.misses) == (1, 1)

    async def test_cache_survives_a_new_instance(self, tmp_path):
        await _collect(_tts(tmp_path), CALL_GREETING)
        volc = FakeVolc()
        await _collect(_tts(tmp_path, volc), CALL_GREETING)
        assert volc.calls == []

    async def test_different_voice_misses(self, tmp_path):
        await _collect(_tts(tmp_path), CALL_GREETING)
        volc = FakeVolc()
        other = CachedTts(volc, tmp_path, voice="v2", speed_ratio=1.0)
        await _collect(other, CALL_GREETING)
        assert volc.calls == [CALL_GREETING]

    async def test_dynamic_text_is_never_cached(self, tmp_path):
        volc = FakeVolc()
        tts = _tts(tmp_path, volc)
        await _collect(tts, "改好了三个文件")
        await _collect(tts, "改好了三个文件")
        assert volc.calls == ["改好了三个文件", "改好了三个文件"]
        assert list(tmp_path.glob("*.pcm")) == []

    async def test_report_body_is_paid_and_tail_is_cached(self, tmp_path):
        volc = FakeVolc()
        tts = _tts(tmp_path, volc)
        await _collect(tts, finish_report("第一件"))
        await _collect(tts, finish_report("第二件"))
        assert volc.calls == ["第一件", REPORT_DONE, "第二件"]

    async def test_interrupted_synthesis_is_not_stored(self, tmp_path):
        """被打断的半句绝不能落盘——否则以后每次都只念半句。"""
        tts = _tts(tmp_path)
        gen = tts.synthesize(DEFAULT_GREETING)
        await gen.__anext__()
        await gen.aclose()
        assert list(tmp_path.glob("*.pcm")) == []


class TestBudget:
    async def test_cache_hits_are_not_counted(self, tmp_path):
        ledger = UsageLedger(None, owner="t")

        class CountingVolc(FakeVolc):
            async def synthesize(self, text):
                ledger.add_tts_chars(len(text))
                async for chunk in super().synthesize(text):
                    yield chunk

        tts = _tts(tmp_path, CountingVolc(), usage=ledger)
        await _collect(tts, DEFAULT_GREETING)
        await _collect(tts, DEFAULT_GREETING)
        assert ledger.totals()[1] == len(DEFAULT_GREETING)

    async def test_over_cap_raises_and_tells_the_app(self, tmp_path):
        ledger = UsageLedger(None, owner="t", tts_cap_chars=10)
        ledger.add_tts_chars(10)
        told: list[str] = []

        async def notice(message):
            told.append(message)

        volc = FakeVolc()
        tts = _tts(tmp_path, volc, usage=ledger, on_budget=notice)
        with pytest.raises(TtsBudgetExceeded):
            await _collect(tts, "改好了三个文件")
        assert volc.calls == []
        assert told == [TTS_CAP_MESSAGE]

    async def test_cached_sentence_still_plays_over_cap(self, tmp_path):
        """缓存命中不花钱，超了上限照样能念。"""
        await _collect(_tts(tmp_path), CALL_GREETING)
        ledger = UsageLedger(None, owner="t", tts_cap_chars=1)
        ledger.add_tts_chars(5)
        assert await _collect(_tts(tmp_path, usage=ledger), CALL_GREETING)
