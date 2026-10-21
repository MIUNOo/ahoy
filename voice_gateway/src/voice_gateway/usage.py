# SPDX-License-Identifier: AGPL-3.0-only
"""今天在火山上花了多少钱，以及「今天到此为止」的那道闸（2026-09-28）。

**为什么要有它**：2026-09-17 那次事故，系统看起来在正常工作，实际在按墙钟
往 ASR 喂静音，12.6 小时的时长烧完才被发现。按天设一道闸：超了就拒绝新的
付费调用、明说给用户、日志留痕；Mac 控制台上随时看得到今天花了多少。

**记什么**（都按本地时区的自然日）：

- ASR：**真正送出去的音频秒数**（``AsrSession._send_audio`` 那一处），豆包
  流式识别 2.0 按这个计费，4.5 元/小时；
- TTS：**真正交给火山合成的字数**（``TtsClient`` 每次开合成时记一笔，重连
  重念也算，因为那一次也计费），约 5 元/万字。缓存命中根本不经过
  ``TtsClient``，自然不计。

**怎么存**：一个进程一个文件，``<目录>/<YYYY-MM-DD>.<owner>.json``。SIP 网关
和 WS 网关是两个进程，各写各的文件就不需要跨进程加锁；算「今天一共」时把
当天所有 owner 的文件加起来。网关重启后读回自己当天那份，不清零。

**写盘节流**：说话期间每 100ms 记一笔 ASR，每笔都写盘没必要。攒着，距上次
写盘超过 ``flush_interval`` 秒才写一次；进程正常退出前再补一次。最坏情况
（进程被 kill -9）丢最后两秒的账——闸的精度要求远没到这个程度。
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

# 用量到上限的这个比例就在控制台上提示「快到了」。
NEAR_CAP_RATIO = 0.8

# 旧账留多少天。只是为了目录别无限长，不是账本——真要对账去火山控制台。
KEEP_DAYS = 31


@dataclass(frozen=True, slots=True)
class Prices:
    """单价。只用来**估算**金额给人看，真实账单以火山控制台为准。"""

    asr_yuan_per_hour: float = 4.5
    tts_yuan_per_10k_chars: float = 5.0

    def asr_yuan(self, seconds: float) -> float:
        return seconds / 3600 * self.asr_yuan_per_hour

    def tts_yuan(self, chars: int) -> float:
        return chars / 10000 * self.tts_yuan_per_10k_chars

    def total_yuan(self, asr_seconds: float, tts_chars: int) -> float:
        return self.asr_yuan(asr_seconds) + self.tts_yuan(tts_chars)


# 超限时给 App 的人话。**不念**，只走 error 帧到横幅上（和 ASR 额度用完那条
# 同一个出口，见 ws_server 的 on_asr_fatal）。
ASR_CAP_MESSAGE = (
    "今天的语音识别用量到上限了，先停用识别，明天自动恢复。"
    "要放宽的话改 .env 里的 ASR_DAILY_SECONDS_CAP 再重启网关。"
)
TTS_CAP_MESSAGE = (
    "今天的语音合成用量到上限了，回复先只出文字不出声，明天自动恢复。"
    "要放宽的话改 .env 里的 TTS_DAILY_CHARS_CAP 再重启网关。"
)


class UsageLedger:
    """一个进程的用量账本 + 当天全体进程的合计 + 上限判定。

    ``directory=None`` 时只记内存、不落盘（单测和没配目录的场合）。
    上限 ``<= 0`` 表示不设上限。
    """

    def __init__(
        self,
        directory: Path | str | None,
        *,
        owner: str,
        asr_cap_seconds: float = 0,
        tts_cap_chars: int = 0,
        prices: Prices | None = None,
        today: Callable[[], date] = date.today,
        clock: Callable[[], float] = time.monotonic,
        flush_interval: float = 2.0,
    ) -> None:
        self._dir = Path(directory) if directory else None
        self._owner = owner
        self.asr_cap_seconds = float(asr_cap_seconds)
        self.tts_cap_chars = int(tts_cap_chars)
        self.prices = prices or Prices()
        self._today = today
        self._clock = clock
        self._flush_interval = flush_interval
        self._day = today()
        self._asr_seconds, self._tts_chars = self._load_own(self._day)
        # 手机本机识别了几句（2026-10-20）：**不花钱、不计入识别秒数**，只在 status
        # 里报一个数，好看出「今天识别是谁做的」。只记内存（进程重启清零），不进账本文件。
        self._client_asr_utterances = 0
        # 手机本机播报（2026-10-21）：手机念了几句、其中手机**直连云端**合成花掉多少字。
        # 网关的 ``tts_chars`` 不动（网关一个字都没合成）；这两个数只在内存里、只进 status，
        # 好在控制台上看出「今天的播报是谁合成的、手机那边花了多少」。
        self._client_tts_utterances = 0
        self._client_tts_cloud_chars = 0
        self._dirty = False
        self._last_flush = clock()

    # ── 记账 ──────────────────────────────────────────

    def add_asr_seconds(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self._roll()
        self._asr_seconds += seconds
        self._touch()

    def note_client_asr(self, utterances: int = 1) -> None:
        """手机本机识别出了一句（2026-10-20）。不花钱，所以不碰识别秒数和上限。"""
        self._roll()
        self._client_asr_utterances += max(0, utterances)

    @property
    def client_asr_utterances(self) -> int:
        return self._client_asr_utterances

    def note_client_tts(self, cloud_chars: int, provider: str | None = None) -> None:
        """手机本机播报念完一句（2026-10-21）。``cloud_chars`` = 手机直连云端合成花的字数
        （系统语音是 0）。**不碰网关的合成字数和上限**——那是网关自己花的钱。"""
        self._roll()
        self._client_tts_utterances += 1
        self._client_tts_cloud_chars += max(0, int(cloud_chars))

    @property
    def client_tts_cloud_chars(self) -> int:
        return self._client_tts_cloud_chars

    def add_tts_chars(self, chars: int) -> None:
        if chars <= 0:
            return
        self._roll()
        self._tts_chars += chars
        self._touch()

    def _touch(self) -> None:
        self._dirty = True
        if self._clock() - self._last_flush >= self._flush_interval:
            self.flush()

    def _roll(self) -> None:
        """跨过午夜了：把昨天那份写完，今天从零记。"""
        today = self._today()
        if today == self._day:
            return
        self.flush()
        log.info(
            "用量账本换日",
            昨天=self._day.isoformat(),
            识别秒=round(self._asr_seconds, 1),
            合成字=self._tts_chars,
        )
        self._day = today
        self._asr_seconds, self._tts_chars = self._load_own(today)
        self._client_asr_utterances = 0
        self._client_tts_utterances = 0
        self._client_tts_cloud_chars = 0
        self._prune()

    def flush(self) -> None:
        self._last_flush = self._clock()
        if not self._dirty or self._dir is None:
            self._dirty = False
            return
        self._dirty = False
        path = self._path(self._day, self._owner)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "asr_seconds": round(self._asr_seconds, 3),
                        "tts_chars": self._tts_chars,
                    }
                ),
                encoding="utf-8",
            )
            # 原子替换：写到一半被杀也不会留下半个 JSON，下次启动读不回来就是清零。
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("用量账本写盘失败", path=str(path), error=str(exc))

    # ── 读账 ──────────────────────────────────────────

    def totals(self) -> tuple[float, int]:
        """今天全体进程一共用了多少：``(ASR 秒, TTS 字)``。"""
        self._roll()
        asr, tts = self._asr_seconds, self._tts_chars
        if self._dir is None:
            return asr, tts
        prefix = f"{self._day.isoformat()}."
        own = self._path(self._day, self._owner).name
        try:
            others = [
                p
                for p in self._dir.glob(f"{prefix}*.json")
                if p.name != own
            ]
        except OSError:
            others = []
        for path in others:
            a, t = _read(path)
            asr += a
            tts += t
        return asr, tts

    def asr_blocked(self) -> bool:
        if self.asr_cap_seconds <= 0:
            return False
        return self.totals()[0] >= self.asr_cap_seconds

    def tts_blocked(self, chars: int = 0) -> bool:
        """再合成 ``chars`` 个字会不会超。按「这一句合成完会不会越线」判，
        而不是「已经越线了没」——一段几百字的汇报不该把上限冲出去一大截。

        例外：今天一个字还没合成过、而单这一句就比上限长，照样放行一次——
        否则上限配得太小时，一段长汇报会永远念不出来，而且每天都是这样。
        """
        if self.tts_cap_chars <= 0:
            return False
        used = self.totals()[1]
        if used == 0:
            return False
        return used + chars > self.tts_cap_chars

    def snapshot(self) -> dict:
        """``status`` 帧里的 ``usage`` 那一块。"""
        asr, tts = self.totals()
        asr_ratio = asr / self.asr_cap_seconds if self.asr_cap_seconds > 0 else 0.0
        tts_ratio = tts / self.tts_cap_chars if self.tts_cap_chars > 0 else 0.0
        return {
            "date": self._day.isoformat(),
            "asr_seconds": int(asr),
            "tts_chars": tts,
            "estimated_yuan": round(self.prices.total_yuan(asr, tts), 2),
            "asr_cap_seconds": int(self.asr_cap_seconds),
            "tts_cap_chars": self.tts_cap_chars,
            "near_cap": max(asr_ratio, tts_ratio) >= NEAR_CAP_RATIO,
            "asr_blocked": self.asr_cap_seconds > 0 and asr >= self.asr_cap_seconds,
            "tts_blocked": self.tts_cap_chars > 0 and tts >= self.tts_cap_chars,
            # 手机本机识别的句数（不花钱，2026-10-20）。老 App 不认这个键。
            "client_asr_utterances": self._client_asr_utterances,
            # 手机本机播报（2026-10-21）：手机合成念完的句数、手机
            # 直连云端花掉的字数。网关的 tts_chars 不含它们。老 App 不认这两个键。
            "client_tts_utterances": self._client_tts_utterances,
            "client_tts_cloud_chars": self._client_tts_cloud_chars,
        }

    # ── 文件 ──────────────────────────────────────────

    def _path(self, day: date, owner: str) -> Path:
        assert self._dir is not None
        return self._dir / f"{day.isoformat()}.{owner}.json"

    def _load_own(self, day: date) -> tuple[float, int]:
        if self._dir is None:
            return 0.0, 0
        return _read(self._path(day, self._owner))

    def _prune(self) -> None:
        if self._dir is None:
            return
        cutoff = (self._day - timedelta(days=KEEP_DAYS)).isoformat()
        try:
            for path in self._dir.glob("*.json"):
                if path.name[:10] < cutoff:
                    path.unlink(missing_ok=True)
        except OSError:
            pass


def _read(path: Path) -> tuple[float, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return float(data.get("asr_seconds") or 0), int(data.get("tts_chars") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0, 0


# 进程内那一本账。惰性建：要读配置，而单测不该在导入时就去碰磁盘。
_ledger: UsageLedger | None = None


def process_ledger(owner: str = "ws") -> UsageLedger:
    global _ledger
    if _ledger is None:
        from .config import settings

        _ledger = UsageLedger(
            settings.usage_path,
            owner=owner,
            asr_cap_seconds=settings.asr_daily_seconds_cap,
            tts_cap_chars=settings.tts_daily_chars_cap,
            prices=Prices(
                asr_yuan_per_hour=settings.asr_yuan_per_hour,
                tts_yuan_per_10k_chars=settings.tts_yuan_per_10k_chars,
            ),
        )
    return _ledger
