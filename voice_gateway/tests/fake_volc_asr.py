# SPDX-License-Identifier: AGPL-3.0-only
"""一个本机的假火山 v3 流式 ASR（2026-10-05）。

真 websocket、真协议帧。和测试里的 ``FakeSocket`` 不同，它记的是**服务端真正读到的
音频字节**，不是客户端以为自己送了多少——这次的病就出在这两个数对不上：真机日志里
本地记「送进去 7.38 秒」，火山「消化到 0 秒」、8 秒后回 45000081。

每条连接按 ``plan(第几条连接)`` 行事（:class:`ConnPlan`）：

- ``handshake_delay``：握手前睡这么久（真机慢的那次 8.93 秒）。
- ``stall_after_config``：回完配置包回执就**不再从 socket 读**（``transport.pause_reading``）。
  客户端那头 ``send()`` 照样成功——字节进了本机内核的收发缓冲，卡在半路，和一条到火山的
  路堵住时一模一样；服务端读到的音频是 0。
- 发了配置包、``idle_timeout`` 秒没读到音频包：回 45000081，连接不关（真火山就是这样）。
- 正常连接：每个音频包回一帧进度（``audio_info.duration`` = 已读到的毫秒）；收到结束包回
  定稿「收到N字节」并关连接。
- 只握手不发配置包：一直挂着。

单测和临时实例端到端（``scratchpad`` 里的启动脚本）共用这一份。不花火山一分钱。
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import websockets

from voice_gateway.volc_protocol import (
    Compression,
    Flags,
    MessageType,
    Serialization,
    build,
    json_payload,
    parse,
)

BYTES_PER_MS = 16  # 8kHz 16bit


@dataclass
class ConnPlan:
    handshake_delay: float = 0.0
    stall_after_config: bool = False
    idle_timeout: float = 8.0


@dataclass
class ConnRecord:
    no: int
    opened_at: float = 0.0
    handshaked_at: float | None = None
    config_at: float | None = None
    audio_bytes: int = 0
    audio_packets: int = 0
    got_last: bool = False
    sent_81: bool = False
    final_text: str | None = None


@dataclass
class FakeVolcAsr:
    plan: Callable[[int], ConnPlan] = field(default=lambda _no: ConnPlan())
    conns: list[ConnRecord] = field(default_factory=list)
    log: Callable[..., None] | None = None
    _server: object | None = None
    port: int = 0
    started: float = field(default_factory=time.monotonic)
    _pending: dict = field(default_factory=dict)
    _stalled: set = field(default_factory=set)

    def _note(self, event: str, **kw) -> None:
        if self.log is not None:
            self.log(event=event, t=round(time.monotonic() - self.started, 2), **kw)

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> str:
        self._server = await websockets.serve(
            self._handle, host, port, max_size=None, process_request=self._process_request
        )
        self.port = self._server.sockets[0].getsockname()[1]
        return f"ws://{host}:{self.port}/api/v3/sauc/bigmodel_async"

    async def aclose(self) -> None:
        for ws in self._stalled:
            ws.transport.abort()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()

    def received_seconds(self, no: int) -> float:
        return round(self.conns[no - 1].audio_bytes / BYTES_PER_MS / 1000, 2)

    async def _process_request(self, connection, request):
        record = ConnRecord(no=len(self.conns) + 1, opened_at=time.monotonic())
        self.conns.append(record)
        plan = self.plan(record.no)
        self._pending[id(connection)] = (record, plan)
        self._note("握手开始", 第几条=record.no, 故意慢秒=plan.handshake_delay)
        if plan.handshake_delay:
            await asyncio.sleep(plan.handshake_delay)
        return None

    async def _handle(self, ws) -> None:
        record, plan = self._pending.pop(id(ws))
        record.handshaked_at = time.monotonic()
        self._note("握手完成", 第几条=record.no)
        last_packet = [time.monotonic()]
        watchdog: asyncio.Task | None = None

        async def starve_watch() -> None:
            while True:
                await asyncio.sleep(0.05)
                if time.monotonic() - last_packet[0] >= plan.idle_timeout:
                    record.sent_81 = True
                    self._note("回 45000081（等不到下一个包）", 第几条=record.no,
                               读到音频秒=self.received_seconds(record.no))
                    with contextlib.suppress(Exception):
                        await ws.send(_error_frame(
                            45000081,
                            '{"error":"[Timeout waiting next packet] waiting next packet timeout: '
                            f'{plan.idle_timeout:.6f} seconds, session has ended"}}',
                        ))
                    return

        try:
            async for raw in ws:
                message = parse(raw)
                if message.type == MessageType.FULL_CLIENT_REQUEST:
                    record.config_at = last_packet[0] = time.monotonic()
                    self._note("收到配置包", 第几条=record.no)
                    await ws.send(_response({"audio_info": {"duration": 0}, "result": {"text": ""}}))
                    watchdog = asyncio.create_task(starve_watch())
                    if plan.stall_after_config:
                        # 路堵了：之后客户端写的字节都卡在半路，一个都读不到。
                        self._note("这条路堵住了（不再读 socket）", 第几条=record.no)
                        ws.transport.pause_reading()
                        # 也不再从 websockets 的接收队列里取：取一帧它就会自己 resume_reading。
                        # 不读 socket 就看不到对面关连接，挂够了自己掐掉。
                        self._stalled.add(ws)
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(ws.wait_closed(), plan.idle_timeout + 3.0)
                        ws.transport.abort()
                        return
                elif message.type == MessageType.AUDIO_ONLY_REQUEST:
                    last_packet[0] = time.monotonic()
                    record.audio_bytes += len(message.payload)
                    record.audio_packets += 1
                    ms = record.audio_bytes // BYTES_PER_MS
                    if message.is_last:
                        record.got_last = True
                        text = f"收到{record.audio_bytes}字节"
                        record.final_text = text
                        await ws.send(_response({
                            "audio_info": {"duration": ms},
                            "result": {"text": text, "utterances": [
                                {"text": text, "definite": True, "start_time": 0, "end_time": ms}
                            ]},
                        }))
                        self._note("回定稿", 第几条=record.no, text=text,
                                   读到音频秒=self.received_seconds(record.no))
                        await ws.close()
                        return
                    await ws.send(_response({"audio_info": {"duration": ms}, "result": {"text": ""}}))
        except websockets.ConnectionClosed:
            pass
        finally:
            if watchdog is not None:
                watchdog.cancel()
            self._note("连接结束", 第几条=record.no, 读到音频秒=self.received_seconds(record.no),
                       收到结束包=record.got_last)


def _response(payload: dict) -> bytes:
    return build(
        MessageType.FULL_SERVER_RESPONSE,
        json_payload(payload),
        flags=Flags.POSITIVE_SEQUENCE,
        sequence=1,
        serialization=Serialization.JSON,
        compression=Compression.GZIP,
    )


def _error_frame(code: int, detail: str) -> bytes:
    body = detail.encode("utf-8")
    return (
        bytes([0x11, (MessageType.ERROR_RESPONSE << 4) | 0x00, 0x10, 0x00])
        + struct.pack(">I", code)
        + struct.pack(">I", len(body))
        + body
    )
