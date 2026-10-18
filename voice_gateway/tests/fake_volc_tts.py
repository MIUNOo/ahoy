# SPDX-License-Identifier: AGPL-3.0-only
"""一个本机的假火山双向流式 TTS 服务（2026-09-29 第七轮）。

真 websocket、真协议帧，行为照真服务：一句话的音频是**服务端自己一口气往外推**
的，客户端中途不读了，剩下的帧照样推过来、堆在那条连接上。拿它复现「撤回一句
正在合成的话，下一句握手先读到上一句的残帧」——以及那次残帧之后关旧连接干等
10 秒的真凶：客户端接收队列满了（websockets 默认 16 帧）就暂停读 socket，服务端
回的关闭帧读不到，``close()`` 只好等满 ``close_timeout``。

单测和临时实例端到端（``scratchpad`` 里的启动脚本）共用这一份。不花火山一分钱。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import websockets

from voice_gateway.volc_protocol import (
    Compression,
    Flags,
    MessageType,
    Serialization,
    TtsEvent,
    build,
    json_payload,
    parse,
)

# 真服务的音频帧：AUDIO_ONLY_RESPONSE 带事件号 352（TTS_RESPONSE）和 session id。
AUDIO_EVENT = 352
BYTES_PER_AUDIO_FRAME = 1600  # 100ms @ 8kHz 16bit


@dataclass
class Plan:
    """这一句怎么念。"""

    first_delay: float = 0.05
    frames: int = 40
    frame_interval: float = 0.002
    # True：收到文本就把连接掐断（客户端看到的是「合成过程中连接关闭」）。
    fail: bool = False


@dataclass
class Record:
    at: float
    what: str
    text: str = ""
    conn: int = 0


@dataclass
class FakeVolcTts:
    plan: Callable[[str], Plan] = field(default=lambda _text: Plan())
    records: list[Record] = field(default_factory=list)
    connections: int = 0
    _server: object | None = None
    port: int = 0
    started: float = field(default_factory=time.monotonic)

    def _note(self, what: str, text: str = "", conn: int = 0) -> None:
        self.records.append(Record(time.monotonic() - self.started, what, text, conn))

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> str:
        self._server = await websockets.serve(self._handle, host, port, max_size=None)
        self.port = self._server.sockets[0].getsockname()[1]
        return f"ws://{host}:{self.port}/api/v3/tts/bidirection"

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()

    def texts(self, what: str = "task") -> list[str]:
        return [r.text for r in self.records if r.what == what]

    async def _handle(self, ws) -> None:
        self.connections += 1
        conn = self.connections
        self._note("connect", conn=conn)
        streams: set[asyncio.Task] = set()
        pending_finish: dict[str, asyncio.Event] = {}
        try:
            async for raw in ws:
                message = parse(raw)
                event = message.event
                sid = message.session_id or ""
                if event == TtsEvent.START_CONNECTION:
                    await ws.send(_event(TtsEvent.CONNECTION_STARTED))
                elif event == TtsEvent.START_SESSION:
                    await ws.send(_event(TtsEvent.SESSION_STARTED, sid))
                    pending_finish[sid] = asyncio.Event()
                elif event == TtsEvent.TASK_REQUEST:
                    text = message.json().get("req_params", {}).get("text", "")
                    plan = self.plan(text)
                    self._note("task", text, conn)
                    if plan.fail:
                        self._note("fail", text, conn)
                        ws.transport.abort()
                        return
                    finish = pending_finish.setdefault(sid, asyncio.Event())
                    task = asyncio.create_task(self._stream(ws, sid, text, plan, finish, conn))
                    streams.add(task)
                    task.add_done_callback(streams.discard)
                elif event == TtsEvent.FINISH_SESSION:
                    pending_finish.setdefault(sid, asyncio.Event()).set()
                elif event == TtsEvent.FINISH_CONNECTION:
                    return
        except websockets.ConnectionClosed:
            pass
        finally:
            self._note("disconnect", conn=conn)
            for task in streams:
                task.cancel()

    async def _stream(self, ws, sid: str, text: str, plan: Plan, finish, conn: int) -> None:
        try:
            await asyncio.sleep(plan.first_delay)
            for _ in range(plan.frames):
                await ws.send(_audio(sid))
                await asyncio.sleep(plan.frame_interval)
            await ws.send(_event(TtsEvent.TTS_SENTENCE_END, sid))
            await finish.wait()
            await ws.send(_event(TtsEvent.SESSION_FINISHED, sid))
            self._note("finished", text, conn)
        except (websockets.ConnectionClosed, asyncio.CancelledError):
            self._note("stream-cut", text, conn)


def _event(event: TtsEvent, sid: str | None = None) -> bytes:
    return build(
        MessageType.FULL_SERVER_RESPONSE,
        json_payload({}),
        flags=Flags.WITH_EVENT,
        event=int(event),
        session_id=sid,
        compression=Compression.NONE,
    )


def _audio(sid: str) -> bytes:
    return build(
        MessageType.AUDIO_ONLY_RESPONSE,
        b"\x11" * BYTES_PER_AUDIO_FRAME,
        flags=Flags.WITH_EVENT,
        event=AUDIO_EVENT,
        session_id=sid,
        serialization=Serialization.NONE,
        compression=Compression.NONE,
    )
