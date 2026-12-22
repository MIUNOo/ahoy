# SPDX-License-Identifier: AGPL-3.0-only
"""反复点进、退出会话页，问候语不许重复、不许串到后一次进入上（2026-12-22）。

真机报的：「反复点进 session 和退出 session 会导致首句问候乱序或者重复」。网关这头两个成因，
都要手机收得慢（长 transcript 每进一次整段重补，发送堵住）才露出来：

1. **取消了两次**：``session_close`` 取消问候任务，它收尾时要发 ``say_abort`` / ``say_end``；
   帧堵在发送上还没发完，紧跟着的 ``session_open`` 又对同一个任务 cancel 了一次，收尾被
   打断，那两帧就没了。手机本机播报时上一句没人叫停，和新的一句接着念成两遍。
2. **读循环卡在补历史上**：``session_open`` 要等整段 transcript 补完才返回，这期间手机发来的
   ``session_close`` / 下一次 ``session_open`` 读不到——用户早走了，上一次的问候还在念；
   等读到时再给下一次进入念一遍。

这里跑的是真的 ``run_session`` + 真的 ``CallSession``，只把 task-server、火山换成假件。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from test_client_asr import SpyAsr
from test_stale_report import _until
from test_ws_server import (
    FakeServerConn,
    FakeTasks,
    TestGreetingWaitsForTheSessionPage,
    _event,
    _session,
)

from voice_gateway import ws_server
from voice_gateway.ws_server import AppClient, WsConnection


class LiveConn:
    """一条能边跑边喂帧的假 WS：``feed`` 一帧、``close_peer`` 收线，发出去的按先后记在 ``sent``。

    ``send_yields``：发一帧让出几圈事件循环（真连接发送缓冲满了就会让出，手机收得越慢越久）。
    ``history_gate``：关着时 transcript 帧堵在发送上（手机还没把前面的收完）。
    """

    def __init__(self, send_yields: int = 0) -> None:
        self._incoming: asyncio.Queue = asyncio.Queue()
        self.sent: list[str | bytes] = []
        self.remote_address = ("10.0.0.9", 55123)
        self.send_yields = send_yields
        self.history_gate = asyncio.Event()
        self.history_gate.set()

    def feed(self, **frame) -> None:
        self._incoming.put_nowait(json.dumps(frame))

    def close_peer(self) -> None:
        self._incoming.put_nowait(None)

    async def __aiter__(self):
        while True:
            item = await self._incoming.get()
            if item is None:
                return
            yield item

    async def send(self, data) -> None:
        if isinstance(data, str) and '"type": "transcript"' in data:
            await self.history_gate.wait()
        for _ in range(self.send_yields):
            await asyncio.sleep(0)
        self.sent.append(data)

    async def close(self, code=1000, reason="") -> None:
        pass

    def line(self) -> list[str]:
        """发出去的帧按先后排成一条线，只留和问候有关的；连着的音频帧并成一个 ``pcm``。"""
        out: list[str] = []
        for message in self.sent:
            if isinstance(message, bytes):
                if not out or out[-1] != "pcm":
                    out.append("pcm")
                continue
            frame = json.loads(message)
            kind = frame["type"]
            if kind in ("say", "say_abort"):
                out.append(f"{kind}:{frame.get('speech_id', '')}")
            elif kind in ("say_start", "say_end"):
                out.append(kind)
            elif kind == "session_event" and frame.get("bound"):
                out.append("bound:" + frame["session"]["id"])
        return out

    def transcripts(self) -> list[tuple[str, int]]:
        frames = [json.loads(m) for m in self.sent if isinstance(m, str)]
        return [(f["session_id"], f["seq"]) for f in frames if f["type"] == "transcript"]


class LongGreetingTts:
    """问候语合成出来两秒（100 帧）：够长，退出会话页时它一定还在念。"""

    def __init__(self, *a, **kw) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def synthesize(self, text: str):
        for _ in range(100):
            yield b"\x33" * 320
            await asyncio.sleep(0)


class QuietAsr(SpyAsr):
    """没人说话的 ASR：这里只看问候，识别那头安静待着就行。"""

    def __init__(self, *a, **kw) -> None:
        super().__init__()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _wire(monkeypatch, tasks: FakeTasks) -> None:
    """run_session 的外围换成假件；会话是真的 CallSession，问候走真的 say()。"""
    real_make_session = ws_server._make_session
    TestGreetingWaitsForTheSessionPage._wire(monkeypatch, tasks, script=[])
    monkeypatch.setattr(ws_server, "_make_session", real_make_session)
    monkeypatch.setattr(ws_server, "AsrSession", QuietAsr)
    monkeypatch.setattr(ws_server, "TtsClient", LongGreetingTts)
    monkeypatch.setattr(ws_server, "CachedTts", lambda inner, *a, **kw: inner)


def _greetings(line: list[str]) -> list[list[str]]:
    """把那条线按 ``say_start`` 切开：每一段是一句问候从开念到下一句开念之前发的帧。"""
    spans: list[list[str]] = []
    for item in line:
        if item == "say_start":
            spans.append([])
        elif spans and not item.startswith("bound:"):
            spans[-1].append(item)
    return spans


def _assert_every_dropped_greeting_was_called_off(line: list[str], *, client_tts: bool) -> None:
    """被掐掉的每一句都要有始有终：``say_abort``（手机清掉这句）在前、``say_end`` 在后。"""
    spans = _greetings(line)
    assert spans, f"一句问候都没念：{line}"
    for index, span in enumerate(spans[:-1]):
        aborts = [item for item in span if item.startswith("say_abort")]
        assert aborts, f"第 {index + 1} 句问候被掐掉了却没叫手机停（少了 say_abort）：{line}"
        assert span[-1] == "say_end", f"第 {index + 1} 句问候没收尾（少了 say_end）：{line}"
        assert span.index(aborts[0]) < span.index("say_end"), line
        if client_tts:
            said = [item for item in span if item.startswith("say:")]
            # 手机本机播报：作废的得是这一句的编号，不然手机不认。
            assert not said or aborts[0] == said[0].replace("say:", "say_abort:"), line


async def _spin(turns: int) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


async def _run(conn: WsConnection) -> asyncio.Task:
    run = asyncio.create_task(ws_server.run_session(conn))
    await asyncio.sleep(0.02)  # 握手后的那几帧（会话列表、能力）发完
    return run


async def _hang_up(fake: LiveConn, run: asyncio.Task) -> None:
    fake.close_peer()
    await asyncio.wait_for(run, 5)


@pytest.mark.parametrize("client_tts", [False, True], ids=["网关合成", "手机本机播报"])
@pytest.mark.parametrize("send_yields", [0, 1, 3])
@pytest.mark.parametrize("gap", [0, 1, 2, 3, 5, 8])
class TestQuickReentryNeverLosesTheAbort:
    """退出紧跟着再进：上一句问候的 ``say_abort`` / ``say_end`` 一帧都不能少。

    ``gap`` 是手机两帧之间隔了几圈事件循环，``send_yields`` 是发一帧要让出几圈——两个数
    凑巧时（修之前比如 网关合成 gap=3 / send_yields=1、手机本机播报 gap=8 / send_yields=3），
    第二次 cancel 正好落在上一句的收尾上。
    """

    async def test_in_out_in_out_in(self, monkeypatch, gap, send_yields, client_tts):
        tasks = FakeTasks([_session("s1"), _session("s2", "乙")])
        _wire(monkeypatch, tasks)
        fake = LiveConn(send_yields)
        conn = WsConnection(fake)
        conn.client_tts = client_tts
        run = await _run(conn)

        fake.feed(type="session_open", session_id="s1")
        await _until(lambda: "say_start" in fake.line())
        await asyncio.sleep(0.05)  # 第一句问候念着
        fake.feed(type="session_close")
        await _spin(gap)
        fake.feed(type="session_open", session_id="s1")
        await _spin(gap)
        fake.feed(type="session_close")
        await _spin(gap)
        fake.feed(type="session_open", session_id="s2")
        await _until(lambda: "bound:s2" in fake.line())
        await asyncio.sleep(0.1)

        line = fake.line()
        _assert_every_dropped_greeting_was_called_off(line, client_tts=client_tts)
        last = _greetings(line)[-1]
        assert not any(item.startswith("say_abort") for item in last), (
            f"最后停在会话页上，这一句问候不该被掐：{line}"
        )
        # 最后这一句是给最后进的那个会话的：它开念时前面的都收完尾了。
        final_start = len(line) - 1 - line[::-1].index("say_start")
        assert line[:final_start].count("say_start") == line[:final_start].count("say_end"), line
        await _hang_up(fake, run)

    async def test_ending_on_the_list_page_leaves_nothing_speaking(
        self, monkeypatch, gap, send_yields, client_tts
    ):
        tasks = FakeTasks([_session("s1")])
        _wire(monkeypatch, tasks)
        fake = LiveConn(send_yields)
        conn = WsConnection(fake)
        conn.client_tts = client_tts
        run = await _run(conn)

        fake.feed(type="session_open", session_id="s1")
        await _until(lambda: "say_start" in fake.line())
        await asyncio.sleep(0.05)
        fake.feed(type="session_close")
        await _spin(gap)
        fake.feed(type="session_open", session_id="s1")
        await _spin(gap)
        fake.feed(type="session_close")
        await asyncio.sleep(0.1)

        line = fake.line()
        # 最后停在列表页：每一句问候（连最后那句）都得叫停、收尾。补一个空段当哨兵。
        _assert_every_dropped_greeting_was_called_off(line + ["say_start"], client_tts=client_tts)
        await _hang_up(fake, run)


class TestReadLoopDoesNotWaitForHistory:
    """补历史堵在发送上时，读循环照样读得到 ``session_close`` 和下一次 ``session_open``。"""

    @staticmethod
    def _tasks() -> FakeTasks:
        return FakeTasks(
            [_session("s1"), _session("s2", "乙")],
            transcript={
                "s1": [_event(seq, text=f"甲{seq}") for seq in range(1, 41)],
                "s2": [_event(seq, text=f"乙{seq}") for seq in range(1, 4)],
            },
        )

    async def test_leaving_mid_history_stops_that_greeting_and_that_history(self, monkeypatch):
        """进 A（历史补到一半）→ 退出 → 进 B：A 的问候当场停，A 的历史不再补，B 只问候一次。"""
        _wire(monkeypatch, self._tasks())
        fake = LiveConn()
        fake.history_gate.clear()  # 手机还没把前面的收完：transcript 堵在发送上
        run = await _run(WsConnection(fake))

        fake.feed(type="session_open", session_id="s1")
        await _until(lambda: "pcm" in fake.line())  # A 的问候念着，A 的历史还堵着
        fake.feed(type="session_close")
        fake.feed(type="session_open", session_id="s2")
        try:
            await _until(lambda: "bound:s2" in fake.line(), limit=1000)
        except AssertionError:
            pytest.fail(f"读循环卡在给 s1 补历史上，没读到退出和下一次进入：{fake.line()}")
        await _until(lambda: fake.line().count("say_start") == 2)
        await asyncio.sleep(0.05)
        fake.history_gate.set()
        await _until(lambda: ("s2", 3) in fake.transcripts())

        line = fake.line()
        _assert_every_dropped_greeting_was_called_off(line, client_tts=False)
        assert line.count("say_start") == 2, f"进了两次会话页，问候不该多于两句：{line}"
        assert not any(item.startswith("say_abort") for item in _greetings(line)[-1]), line
        assert [sid for sid, _ in fake.transcripts() if sid == "s1"] == [], (
            "用户已经离开 s1 了，它的历史不该再往下补"
        )
        assert fake.transcripts() == [("s2", 1), ("s2", 2), ("s2", 3)], "s2 的历史要补全，不混进别的会话的行"
        await _hang_up(fake, run)

    async def test_leaving_mid_history_for_the_list_page_goes_quiet(self, monkeypatch):
        """进 A（历史补到一半）→ 退出、停在列表页：问候当场停，不等历史补完。"""
        _wire(monkeypatch, self._tasks())
        fake = LiveConn()
        fake.history_gate.clear()
        run = await _run(WsConnection(fake))

        fake.feed(type="session_open", session_id="s1")
        await _until(lambda: "pcm" in fake.line())
        fake.feed(type="session_close")
        try:
            await _until(lambda: "say_end" in fake.line(), limit=1000)
        except AssertionError:
            pytest.fail(f"退出会话页了问候还在念（读循环卡在补历史上）：{fake.line()}")
        line = fake.line()
        assert line.index("say_abort:") < line.index("say_end"), line
        fake.history_gate.set()
        await asyncio.sleep(0.05)
        assert fake.transcripts() == [], "退出去了，历史不该再补"
        await _hang_up(fake, run)

    async def test_staying_on_the_page_still_gets_the_whole_history(self, monkeypatch):
        """没退出就照常：历史一行不少、按序到，问候念它的。"""
        _wire(monkeypatch, self._tasks())
        fake = LiveConn(send_yields=1)
        run = await _run(WsConnection(fake))
        fake.feed(type="session_open", session_id="s1")
        await _until(lambda: ("s1", 40) in fake.transcripts())
        assert fake.transcripts() == [("s1", seq) for seq in range(1, 41)]
        assert fake.line()[:2] == ["bound:s1", "say_start"]
        await _hang_up(fake, run)


class TestBackgroundReplayIsOptIn:
    """后台补历史只给「用户自己进会话页」那条路；别的绑定照旧等补完才返回。"""

    @staticmethod
    def _client(fake: FakeServerConn) -> AppClient:
        tasks = FakeTasks(
            [_session("s1")], transcript={"s1": [_event(1), _event(2, text="第二行")]}
        )
        return AppClient(WsConnection(fake), tasks)

    @staticmethod
    def _seqs(fake: FakeServerConn) -> list[int]:
        return [f["seq"] for f in fake.text_frames if f["type"] == "transcript"]

    async def test_a_report_bind_still_replays_before_returning(self):
        """接播报顺带的绑定（announce=False）：历史补完才返回，后面紧跟着念播报稿。"""
        fake = FakeServerConn()
        client = self._client(fake)
        client.replay_in_background = True
        await client.bind(_session("s1"), announce=False)
        assert self._seqs(fake) == [1, 2]

    async def test_by_default_bind_waits_for_the_history(self):
        fake = FakeServerConn()
        client = self._client(fake)
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        assert self._seqs(fake) == [1, 2]

    async def test_a_background_replay_finishes_on_its_own(self):
        fake = FakeServerConn()
        client = self._client(fake)
        client.replay_in_background = True
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        await _until(lambda: self._seqs(fake) == [1, 2])

    async def test_session_close_cuts_a_background_replay(self):
        fake = FakeServerConn()
        client = self._client(fake)
        client.replay_in_background = True
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        await client.handle_control({"type": "session_close"})
        await _spin(5)
        assert self._seqs(fake) == []
        assert client.last_seq == 0 and client.agent_session_id is None
