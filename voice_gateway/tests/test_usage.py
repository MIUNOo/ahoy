# SPDX-License-Identifier: AGPL-3.0-only
"""今日花费的账本：累计、跨日、持久化、上限、金额估算。"""

from __future__ import annotations

import json
from datetime import date

import pytest

from voice_gateway.usage import NEAR_CAP_RATIO, Prices, UsageLedger


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class Day:
    def __init__(self, d: date) -> None:
        self.d = d

    def __call__(self) -> date:
        return self.d


def _ledger(tmp_path, owner="ws", **kw):
    kw.setdefault("today", Day(date(2026, 9, 28)))
    kw.setdefault("clock", Clock())
    return UsageLedger(tmp_path, owner=owner, **kw)


class TestPrices:
    def test_one_hour_of_asr_is_four_and_a_half(self):
        assert Prices().asr_yuan(3600) == pytest.approx(4.5)

    def test_ten_thousand_chars_is_five(self):
        assert Prices().tts_yuan(10000) == pytest.approx(5.0)

    def test_total(self):
        # 3 分 12 秒识别 + 1840 字合成
        assert Prices().total_yuan(192, 1840) == pytest.approx(0.24 + 0.92)

    def test_prices_are_configurable(self):
        assert Prices(asr_yuan_per_hour=9).asr_yuan(1800) == pytest.approx(4.5)


class TestAccumulate:
    def test_adds_up(self, tmp_path):
        ledger = _ledger(tmp_path)
        ledger.add_asr_seconds(0.1)
        ledger.add_asr_seconds(0.1)
        ledger.add_tts_chars(12)
        asr, tts = ledger.totals()
        assert asr == pytest.approx(0.2)
        assert tts == 12

    def test_ignores_non_positive(self, tmp_path):
        ledger = _ledger(tmp_path)
        ledger.add_asr_seconds(0)
        ledger.add_tts_chars(-3)
        assert ledger.totals() == (0.0, 0)


class TestPersistence:
    def test_survives_a_restart(self, tmp_path):
        ledger = _ledger(tmp_path)
        ledger.add_asr_seconds(30)
        ledger.add_tts_chars(100)
        ledger.flush()
        again = _ledger(tmp_path)
        assert again.totals() == (pytest.approx(30), 100)

    def test_writes_are_throttled_but_flush_forces(self, tmp_path):
        clock = Clock()
        ledger = _ledger(tmp_path, clock=clock, flush_interval=2.0)
        ledger.add_asr_seconds(1)
        path = tmp_path / "2026-09-28.ws.json"
        assert not path.exists(), "两秒内不该每一笔都写盘"
        clock.t = 2.5
        ledger.add_asr_seconds(1)
        assert json.loads(path.read_text())["asr_seconds"] == pytest.approx(2)

    def test_sums_every_process_of_the_day(self, tmp_path):
        """SIP 网关和 WS 网关各写各的文件，合计时加起来。"""
        sip = _ledger(tmp_path, owner="sip")
        sip.add_asr_seconds(100)
        sip.flush()
        ws = _ledger(tmp_path, owner="ws")
        ws.add_asr_seconds(20)
        assert ws.totals()[0] == pytest.approx(120)

    def test_corrupt_file_counts_as_zero(self, tmp_path):
        (tmp_path / "2026-09-28.ws.json").write_text("{半个")
        assert _ledger(tmp_path).totals() == (0.0, 0)

    def test_memory_only_without_directory(self):
        ledger = UsageLedger(None, owner="x")
        ledger.add_tts_chars(5)
        ledger.flush()
        assert ledger.totals() == (0.0, 5)


class TestDayRollover:
    def test_new_day_starts_from_zero_and_keeps_yesterday_on_disk(self, tmp_path):
        day = Day(date(2026, 9, 28))
        ledger = _ledger(tmp_path, today=day)
        ledger.add_asr_seconds(500)
        day.d = date(2026, 9, 29)
        assert ledger.totals() == (0.0, 0)
        ledger.add_tts_chars(7)
        ledger.flush()
        assert json.loads((tmp_path / "2026-09-28.ws.json").read_text())[
            "asr_seconds"
        ] == pytest.approx(500)
        assert ledger.snapshot()["date"] == "2026-09-29"

    def test_other_process_files_from_yesterday_do_not_count(self, tmp_path):
        old = _ledger(tmp_path, owner="sip", today=Day(date(2026, 9, 27)))
        old.add_asr_seconds(999)
        old.flush()
        assert _ledger(tmp_path).totals()[0] == 0

    def test_very_old_files_are_pruned_on_rollover(self, tmp_path):
        (tmp_path / "2026-07-01.ws.json").write_text('{"asr_seconds": 1}')
        day = Day(date(2026, 9, 28))
        ledger = _ledger(tmp_path, today=day)
        day.d = date(2026, 9, 29)
        ledger.totals()
        assert not (tmp_path / "2026-07-01.ws.json").exists()


class TestCaps:
    def test_asr_blocks_once_the_cap_is_reached(self, tmp_path):
        ledger = _ledger(tmp_path, asr_cap_seconds=60)
        ledger.add_asr_seconds(59.9)
        assert not ledger.asr_blocked()
        ledger.add_asr_seconds(0.1)
        assert ledger.asr_blocked()

    def test_zero_cap_means_no_cap(self, tmp_path):
        ledger = _ledger(tmp_path, asr_cap_seconds=0, tts_cap_chars=0)
        ledger.add_asr_seconds(10**6)
        ledger.add_tts_chars(10**7)
        assert not ledger.asr_blocked()
        assert not ledger.tts_blocked(100)

    def test_tts_blocks_if_this_sentence_would_cross_the_cap(self, tmp_path):
        ledger = _ledger(tmp_path, tts_cap_chars=100)
        ledger.add_tts_chars(90)
        assert not ledger.tts_blocked(10)
        assert ledger.tts_blocked(11)

    def test_tts_lets_the_first_long_sentence_of_the_day_through(self, tmp_path):
        """上限配得太小时，一段长汇报不能永远念不出来。"""
        ledger = _ledger(tmp_path, tts_cap_chars=100)
        assert not ledger.tts_blocked(500)

    def test_cap_counts_other_processes_too(self, tmp_path):
        sip = _ledger(tmp_path, owner="sip")
        sip.add_asr_seconds(60)
        sip.flush()
        assert _ledger(tmp_path, asr_cap_seconds=60).asr_blocked()


class TestSnapshot:
    def test_fields(self, tmp_path):
        ledger = _ledger(tmp_path, asr_cap_seconds=3600, tts_cap_chars=20000)
        ledger.add_asr_seconds(192.4)
        ledger.add_tts_chars(1840)
        snap = ledger.snapshot()
        assert snap["date"] == "2026-09-28"
        assert snap["asr_seconds"] == 192
        assert snap["tts_chars"] == 1840
        assert snap["estimated_yuan"] == pytest.approx(1.16, abs=0.01)
        assert snap["asr_cap_seconds"] == 3600
        assert snap["tts_cap_chars"] == 20000
        assert snap["near_cap"] is False
        assert snap["asr_blocked"] is False
        assert snap["tts_blocked"] is False

    def test_near_cap(self, tmp_path):
        ledger = _ledger(tmp_path, asr_cap_seconds=100)
        ledger.add_asr_seconds(100 * NEAR_CAP_RATIO)
        assert ledger.snapshot()["near_cap"] is True

    def test_blocked_flags(self, tmp_path):
        ledger = _ledger(tmp_path, tts_cap_chars=10)
        ledger.add_tts_chars(10)
        assert ledger.snapshot()["tts_blocked"] is True
