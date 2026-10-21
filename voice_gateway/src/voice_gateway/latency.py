# SPDX-License-Identifier: AGPL-3.0-only
"""识别延迟的账（2026-10-20，手机本机识别那一轮补的打点）。

两条识别路各记各的，日志字段同名，好在真机上直接对比：

- ``火山``：网关的门 / 松手判定「说完了」（``端点``）→ 火山吐回定稿；
  另记「开请求 → 第一个中间结果」（``首字毫秒``）。以前只有一行「说完后等待」，
  而且是拿 VAD 的 SPEECH_END 量的——App 那条路根本不跑那个 VAD，一直是 None。
- ``手机``：手机自己量好、随 ``transcript {final: true, latency}`` 带上来的数
  （端点在手机上判，网关这边量不到），网关只照抄进同一张表。

每句一行 ``识别延迟``，一通电话挂断 / 一条连接结束时一行 ``识别延迟汇总``
（p50 / p90）。纯计算，不碰 asyncio，单测直接喂时间戳。
"""

from __future__ import annotations

from dataclasses import dataclass, field

SOURCE_VOLC = "火山"
SOURCE_PHONE = "手机"


def percentile(values: list[float], pct: float) -> float | None:
    """最近秩法的分位数（样本少时不插值，p90 就是「十句里第九慢的」）。"""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * pct // 100))  # ceil
    return ordered[int(rank) - 1]


@dataclass
class _Pending:
    began: float
    first_partial: float | None = None
    endpoint: float | None = None
    # 端点之前最后一次有人声的时刻（持续通话：端点 - 收尾停顿）。按住说话就是松手那一刻。
    last_voice: float | None = None
    done: bool = False


@dataclass
class LatencyBook:
    """一段时间（一通电话 / 一条连接）里每句话的识别延迟。"""

    samples: dict[str, list[dict]] = field(default_factory=dict)
    _pending: dict[int, _Pending] = field(default_factory=dict)

    # ── 火山（网关自己量）──────────────────────────────

    def begin(self, request: int | None, at: float) -> None:
        if request is None:
            return
        self._pending[request] = _Pending(began=at)

    def partial(self, request: int | None, at: float) -> int | None:
        """第一个中间结果到了：返回首字毫秒（不是第一个就返回 None）。"""
        pending = self._pending.get(request) if request is not None else None
        if pending is None or pending.first_partial is not None:
            return None
        pending.first_partial = at
        return _ms(at - pending.began)

    def endpoint(self, request: int | None, at: float, *, hangover: float = 0.0) -> None:
        pending = self._pending.get(request) if request is not None else None
        if pending is None or pending.endpoint is not None:
            return
        pending.endpoint = at
        pending.last_voice = at - hangover

    def final(self, request: int | None, at: float) -> dict | None:
        """端点之后的第一条定稿：记一句、返回日志字段。端点之前的定稿（按住时说完的
        前半句）不算——那不是「说完到定稿」。"""
        pending = self._pending.get(request) if request is not None else None
        if pending is None or pending.endpoint is None or pending.done:
            return None
        pending.done = True
        fields = {
            "来源": SOURCE_VOLC,
            "首字毫秒": _ms(pending.first_partial - pending.began)
            if pending.first_partial is not None
            else None,
            "说完到定稿毫秒": _ms(at - pending.endpoint),
            "末尾人声到定稿毫秒": _ms(at - pending.last_voice)
            if pending.last_voice is not None
            else None,
        }
        self._add(SOURCE_VOLC, fields)
        self._pending.pop(request, None)
        return fields

    def forget(self, request: int | None) -> None:
        """这一句被丢弃了（挂断 / 静音时没说完）：不进统计。"""
        if request is not None:
            self._pending.pop(request, None)

    # ── 手机（手机量好带上来）────────────────────────────

    def client(self, latency: dict | None) -> dict | None:
        if not isinstance(latency, dict):
            return None
        fields = {
            "来源": SOURCE_PHONE,
            "首字毫秒": _int_or_none(latency.get("first_partial_ms")),
            "说完到定稿毫秒": _int_or_none(latency.get("endpoint_to_final_ms")),
            "末尾人声到定稿毫秒": _int_or_none(latency.get("voice_to_final_ms")),
        }
        if all(fields[k] is None for k in ("首字毫秒", "说完到定稿毫秒", "末尾人声到定稿毫秒")):
            return None
        self._add(SOURCE_PHONE, fields)
        return fields

    # ── 汇总 ────────────────────────────────────────

    def _add(self, source: str, fields: dict) -> None:
        self.samples.setdefault(source, []).append(fields)

    def summary(self) -> list[dict]:
        """每个来源一行：句数、首字 / 说完到定稿的 p50、p90（毫秒）。"""
        lines: list[dict] = []
        for source, rows in self.samples.items():
            line: dict[str, object] = {"来源": source, "句数": len(rows)}
            for key, label in (("首字毫秒", "首字"), ("说完到定稿毫秒", "说完到定稿")):
                values = [float(r[key]) for r in rows if r.get(key) is not None]
                line[f"{label}p50"] = _int_or_none(percentile(values, 50))
                line[f"{label}p90"] = _int_or_none(percentile(values, 90))
            lines.append(line)
        return lines

    def reset(self) -> None:
        self.samples.clear()
        self._pending.clear()


def _ms(seconds: float) -> int:
    return int(round(seconds * 1000))


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(round(value))
    return None


# ── 播报首包延迟（2026-10-21，手机本机播报那一轮补的打点）──────────────
#
# 「这句话从网关决定要念，到第一块声音出去」各条路同一个口径，``grep 播报延迟`` 一起看：
#
# - ``火山（网关）``：网关开合成 → 火山吐回第一包音频（以前那行「TTS 首包」）；
# - ``手机·系统语音`` / ``手机·火山直连``：手机收到 ``say`` → 第一块音频交给播放引擎
#   （手机量好随 ``say_ack started`` 带上来）；另记网关这边「发出 say → 收到 started」，
#   多出来的就是网络来回。

SPEECH_SOURCE_GATEWAY = "火山（网关）"


@dataclass
class SpeechLatencyBook:
    """一段时间（一通电话 / 一条连接）里每句播报的首包延迟。"""

    samples: dict[str, list[int]] = field(default_factory=dict)
    round_trips: dict[str, list[int]] = field(default_factory=dict)

    def add(self, source: str, first_ms: int | None, *, round_trip_ms: int | None = None) -> None:
        if first_ms is not None:
            self.samples.setdefault(source, []).append(int(first_ms))
        if round_trip_ms is not None:
            self.round_trips.setdefault(source, []).append(int(round_trip_ms))

    def summary(self) -> list[dict]:
        lines: list[dict] = []
        for source in sorted(set(self.samples) | set(self.round_trips)):
            values = [float(v) for v in self.samples.get(source, [])]
            trips = [float(v) for v in self.round_trips.get(source, [])]
            line: dict[str, object] = {
                "来源": source,
                "句数": max(len(values), len(trips)),
                "首包p50": _int_or_none(percentile(values, 50)),
                "首包p90": _int_or_none(percentile(values, 90)),
            }
            if trips:
                line["网关量p50"] = _int_or_none(percentile(trips, 50))
                line["网关量p90"] = _int_or_none(percentile(trips, 90))
            lines.append(line)
        return lines

    def reset(self) -> None:
        self.samples.clear()
        self.round_trips.clear()
