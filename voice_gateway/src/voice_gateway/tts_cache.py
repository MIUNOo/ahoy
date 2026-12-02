# SPDX-License-Identifier: AGPL-3.0-only
"""TTS 固定句缓存（2026-09-28）。

TTS 按合成字数计费（约 5 元/万字）。「你好，我在…」「收到，我这就去办…」
「汇报完毕」这类句子每次一字不差，合成一次存到 Mac 磁盘，之后命中就直接播：
不花钱，还省掉一次首包等待。

**哪些句子算「固定」**：盘点了网关里所有会被 ``say()`` 念出来的字面量常量
（问候语、``dialog.py`` 里写死的回复、``session.py`` 的兜底句），外加
task-server 写死、原样经网关念出来的几句回执（``api.py`` / ``executor.py``）。
**动态拼接的不收**：汇报正文、进度描述、带数字的「还有 N 个等你处理」。清单
就是下面的 :data:`FIXED_PHRASES` 和 :data:`FIXED_SUFFIXES`，改文案时两边
不同步只会少命中一次缓存，不会念错——缓存键就是文本本身。

**结尾那一截也能命中**：汇报稿总是「<正文> 汇报完毕。」，确认类还要在正文后
拼一长串按键说明。整句每次都不一样，但尾巴一样——把尾巴切下来单独走缓存，
正文照常合成。代价是正文和尾巴之间多一个几乎听不出的接缝。

**缓存键** = 文本 + 音色 + 语速 + 采样率。音色或语速一改，键就变了，旧文件
自然不再命中（不删，也就几十 KB）。

**写盘时机**：只有整句合成**完整跑完**才写。播放被打断时生成器会被提前关掉，
那半截音频绝不能落盘——否则以后每次都只念半句。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Protocol

import structlog

from .constants import SAMPLE_RATE
from .i18n import LANG_ZH, t
from .logredact import said
from .tts import TtsFatalError
from .usage import TTS_CAP_MESSAGE, UsageLedger

log = structlog.get_logger(__name__)

# 从缓存读出来按这么大一片往外吐。Player 自己按 20ms 切帧限速，这里只是别
# 一口气把几秒音频塞过去、中间也让出一下事件循环。
CHUNK_BYTES = 3200

# 持续通话里一接通就念的那句。短、确定、每次一样——正适合缓存。
CALL_GREETING = t("call_greeting", LANG_ZH)


def _fixed_phrases() -> frozenset[str]:
    # 延迟导入：dialog / __main__ 反过来也会用到本模块的东西时不成环。
    from .__main__ import DEFAULT_GREETING
    from .dialog import (
        APP_DECISION_HELP,
        AUTO_OFF_CONFIRM,
        DECISION_CONFIRM_ALLOW,
        DECISION_CONFIRM_AUTO,
        DECISION_CONFIRM_CHOICE,
        DECISION_CONFIRM_DENY,
        DECISION_CONFIRM_GENERIC,
        HOTKEY_HELP,
        REPORT_DONE,
        WAITING_IGNORES_VOICE,
    )

    from .recall import (
        NOTHING_TO_REPEAT,
        REPEAT_ALLOWED,
        REPEAT_AUTO,
        REPEAT_CANCELLED,
        REPEAT_CHOSEN,
        REPEAT_DENIED,
        REPEAT_HANDLED,
    )

    return frozenset(
        {
            # ── 网关自己的字面量 ──
            DEFAULT_GREETING,
            CALL_GREETING,
            REPORT_DONE,
            HOTKEY_HELP,
            APP_DECISION_HELP,
            WAITING_IGNORES_VOICE,
            # 决定下来之后紧跟着念的确认（2026-09-29）
            DECISION_CONFIRM_ALLOW,
            DECISION_CONFIRM_DENY,
            DECISION_CONFIRM_AUTO,
            DECISION_CONFIRM_CHOICE,
            DECISION_CONFIRM_GENERIC,
            AUTO_OFF_CONFIRM,
            # dialog.py
            "好的，有需要再打给我。",
            "现在没有需要确认的任务。",
            "正在处理，稍等一下。",
            "现在没有计划要听。",
            "计划内容是空的。",
            "刚才没说什么。",
            "现在没有可选的问题。",
            "抱歉，后台服务连不上，稍后再试。",
            # 按 3 进度 / 按 0 重听（2026-10-01 第九轮）
            NOTHING_TO_REPEAT,
            REPEAT_ALLOWED,
            REPEAT_DENIED,
            REPEAT_CHOSEN,
            REPEAT_AUTO,
            REPEAT_CANCELLED,
            REPEAT_HANDLED,
            "现在没有在做的事。",
            "现在没有在跑的任务。",
            # session.py 的兜底
            "抱歉，这个按键没处理成功。",
            "抱歉，我这边出了点问题。",
            # ── task-server 写死、原样经网关念出来的回执 ──
            "收到，我这就去办，完成之后回拨给你。",
            "好的，我继续做，完成之后回拨给你。",
            "自动批准已关闭，之后需要授权时我会先问你。",
            "plan 模式已关闭，之后派活会直接动手。",
            "好的，那件事就不做了。",
            "有个任务在等你确认。",
            "有个任务在等你决定。",
        }
    )


def _fixed_suffixes() -> tuple[str, ...]:
    from .dialog import APP_DECISION_HELP, HOTKEY_HELP, REPORT_DONE
    from .recall import WAITING_HELP_TAILS

    # 顺序无所谓：split_fixed 会反复剥，直到尾巴不再是其中任何一个。
    # 进度「在等你」那几句末尾的按键提示也是固定尾巴（2026-10-01）。
    return (REPORT_DONE, HOTKEY_HELP, APP_DECISION_HELP, *WAITING_HELP_TAILS)


FIXED_PHRASES: frozenset[str] = frozenset()
FIXED_SUFFIXES: tuple[str, ...] = ()


def _ensure_tables() -> None:
    global FIXED_PHRASES, FIXED_SUFFIXES
    if not FIXED_PHRASES:
        FIXED_PHRASES = _fixed_phrases()
        FIXED_SUFFIXES = _fixed_suffixes()


def is_fixed(text: str) -> bool:
    _ensure_tables()
    return text.strip() in FIXED_PHRASES


def split_fixed(text: str) -> list[tuple[str, bool]]:
    """把一句话切成 ``[(片段, 是否走缓存)]``，按念的顺序。

    整句就是固定句 → 一片走缓存；否则把结尾的固定尾巴一截截剥下来走缓存，
    剩下的正文照常合成。
    """
    _ensure_tables()
    text = text.strip()
    if not text:
        return []
    if text in FIXED_PHRASES:
        return [(text, True)]
    tails: list[str] = []
    body = text
    while True:
        for suffix in FIXED_SUFFIXES:
            if body.endswith(suffix) and body != suffix:
                tails.insert(0, suffix)
                body = body[: -len(suffix)].rstrip()
                break
        else:
            break
        if not body:
            break
    parts: list[tuple[str, bool]] = []
    if body:
        parts.append((body, body in FIXED_PHRASES))
    parts.extend((tail, True) for tail in tails)
    return parts


def cache_key(text: str, voice: str, speed_ratio: float) -> str:
    raw = f"v1|{SAMPLE_RATE}|{voice}|{speed_ratio:.3f}|{text.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


class Synthesizer(Protocol):
    def synthesize(self, text: str) -> AsyncIterator[bytes]: ...


class TtsBudgetExceeded(Exception):
    """今天的合成字数到上限了，这句不合成。"""


class CachedTts:
    """包在 :class:`~voice_gateway.tts.TtsClient` 外面，接口和它一样（``synthesize``）。

    ``CallSession`` 不必知道缓存的存在——它照旧 ``async for chunk in tts.synthesize(text)``。
    """

    def __init__(
        self,
        inner: Synthesizer,
        directory: Path | str | None,
        *,
        voice: str,
        speed_ratio: float,
        usage: UsageLedger | None = None,
        on_budget: Callable[[str], Awaitable[None]] | None = None,
        on_fatal: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._inner = inner
        # 语音合成永久不可用（额度用完、鉴权失败；2026-10-03）：人话交给它（App 横幅）。
        self._on_fatal = on_fatal
        self._dir = Path(directory) if directory else None
        self._voice = voice
        self._speed = speed_ratio
        self._usage = usage
        self._on_budget = on_budget
        # 命中 / 未命中计数，日志和单测用。
        self.hits = 0
        self.misses = 0

    def path_for(self, text: str) -> Path | None:
        if self._dir is None:
            return None
        return self._dir / f"{cache_key(text, self._voice, self._speed)}.pcm"

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        parts = split_fixed(text)
        if not parts:
            return
        # 先把这句要付费的部分算清楚：付费的片段里只要有一段会超上限，整句不念
        # ——念半句（只念个「汇报完毕」）比不念更让人糊涂。
        paid = sum(
            len(seg) for seg, cacheable in parts if not self._cached(seg, cacheable)
        )
        if paid and self._usage is not None and self._usage.tts_blocked(paid):
            log.warning(
                "今日语音合成用量已到上限，这句只出文字",
                本句字数=paid,
                上限字数=self._usage.tts_cap_chars,
            )
            if self._on_budget is not None:
                try:
                    await self._on_budget(TTS_CAP_MESSAGE)
                except Exception:
                    log.exception("用量上限回调失败")
            raise TtsBudgetExceeded(TTS_CAP_MESSAGE)
        try:
            for seg, cacheable in parts:
                if cacheable:
                    async for chunk in self._through_cache(seg):
                        yield chunk
                else:
                    # aclosing：这一句被中途放弃时，里面的合成当场收尾（TtsClient 据此
                    # 扔掉那条还挂着半句话的连接），不留给垃圾回收。
                    async with contextlib.aclosing(self._inner.synthesize(seg)) as inner:
                        async for chunk in inner:
                            yield chunk
        except TtsFatalError as exc:
            # 额度用完 / 鉴权失败（或还在冷静期）：缓存里有的照常念过了，没缓存的
            # 念不了。人话送到 App 横幅上，异常照抛，CallSession 按「只出文字」处理。
            if self._on_fatal is not None:
                try:
                    await self._on_fatal(exc.user_message)
                except Exception:
                    log.exception("语音合成不可用的回调失败")
            raise

    def _cached(self, seg: str, cacheable: bool) -> bool:
        if not cacheable:
            return False
        path = self.path_for(seg)
        return path is not None and path.exists()

    async def _through_cache(self, text: str) -> AsyncIterator[bytes]:
        path = self.path_for(text)
        if path is not None:
            try:
                pcm = path.read_bytes()
            except OSError:
                pcm = b""
            if pcm:
                self.hits += 1
                log.info("TTS 缓存命中", 字数=len(text), 稿子=said(text, 20))
                for offset in range(0, len(pcm), CHUNK_BYTES):
                    yield pcm[offset : offset + CHUNK_BYTES]
                    await asyncio.sleep(0)
                return
        self.misses += 1
        collected = bytearray()
        completed = False
        try:
            async with contextlib.aclosing(self._inner.synthesize(text)) as inner:
                async for chunk in inner:
                    collected.extend(chunk)
                    yield chunk
            completed = True
        finally:
            # 只有完整跑完才落盘。被打断（生成器被提前关掉）时 completed 还是
            # False，那半截绝不能存。
            if completed and path is not None and collected:
                self._store(path, bytes(collected), text)

    def _store(self, path: Path, pcm: bytes, text: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(pcm)
            os.replace(tmp, path)
            log.info("TTS 固定句已缓存", 字数=len(text), 字节=len(pcm), 稿子=said(text, 20))
        except OSError as exc:
            log.warning("TTS 缓存写盘失败", path=str(path), error=str(exc))
