# SPDX-License-Identifier: AGPL-3.0-only
"""进程内的事件总线：把「刚刚发生了什么」推给订阅者。

网关要实时拿到三类东西：transcript 逐条事件、会话状态变化、权限请求。M2 时
这些只落库，网关靠轮询；轮询在这里行不通——权限请求是**阻塞着一个进程**在
等人，多一秒轮询间隔就是多一秒模型停在那儿。所以 M3 加一条 SSE
（``GET /events?after=<global_seq>``），网关订一条、扇给所有 App 连接。

设计上只有两个要点：

- **全局 seq**。每条事件一个进程内单调递增的号，断线重连带 ``after=`` 回来
  补齐。它和 transcript 的会话内 seq 是两回事：那个是持久化的、跨重启有效；
  这个只在本进程有效（进程一重启就从 1 重来），因为它标的是"推送流"的位置，
  而推送流本来就随进程生死。
- **有限缓冲**。断得太久（或订阅者读得太慢）时，缺的那段就是补不齐了——这时
  发一条 ``reset`` 让对方重新拉全量，而不是假装补齐了。默默漏事件比明说丢了
  更糟：会话页会永远停在一个不存在的状态上。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger(__name__)

# 事件类型。和 WS 协议表里的名字一一对应，网关只做转发不做翻译。
EVENT_TRANSCRIPT = "transcript"
EVENT_SESSION = "session"
EVENT_PERMISSION_REQUEST = "permission_request"
EVENT_TASK = "task"
# 自动批准 / plan 模式开关变了（2026-09-30）：``{auto_approve, plan}``，都是切完之后
# 的真实值。App 会话页那个「自动」切换按钮靠它跟服务端对齐——谁切的都一样
# （本机按钮、通话里按 5、别的设备、SIP 电话）。
EVENT_MODE = "mode"
# 会话上「待发」的图片变了（2026-11-01）：``{session_id, images: [{id, width, height}]}``，
# 是变完之后的整份列表。传上来、点 ✕、跟着一句话发出去都推。网关转成 ``image_pending``
# 帧给看着这个会话的 App；老网关不认这个类型，直接忽略。
EVENT_IMAGES = "images"
# 选项目（2026-11-28，docs/2026-11-28-选项目.md）：
# ``access_request``：手机申请了一个白名单之外的项目，Mac 控制台该弹提示了
#   （``{id, state, name, path(~/…), full_path, project_id, requested_at, expires_at}``）。
#   **网关不转发这一条**——它是给 Mac 看的，不是给手机的。
# ``project_access``：一条申请有了结果（``{request_id, id(project_id), state, message}``，
#   state = allowed_once / added / denied / expired）。网关转成 ``project_access`` 帧，
#   只给发起申请的那条连接。里面没有真实路径。
EVENT_ACCESS_REQUEST = "access_request"
EVENT_PROJECT_ACCESS = "project_access"
# 「你落下的那段已经不在缓冲里了，重新拉一次全量」。不是一种业务事件，
# 但走同一条流，因为它必须严格排在补发的事件之前。
EVENT_RESET = "reset"

# 缓冲多少条。一轮任务的 transcript 是几十条量级，两千条够覆盖一次
# 「网关重启 + 几个会话在跑」的窗口，也就几 MB。
DEFAULT_BUFFER = 2000

# 每个订阅者的队列上限。堆到这个数说明对端根本没在读，与其无限涨内存，
# 不如把它标记成掉队，下次它自己会收到 reset。
SUBSCRIBER_QUEUE_MAX = 1000


@dataclass(frozen=True, slots=True)
class Event:
    seq: int
    type: str
    data: dict[str, Any] = field(default_factory=dict)


class _Subscriber:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[Event] = asyncio.Queue(SUBSCRIBER_QUEUE_MAX)
        self.dropped = False

    def offer(self, event: Event) -> None:
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            # 只标记，不在这里塞 reset：队列已经满了，塞不进去。掉队的订阅者
            # 会在下一次读到队尾时发现自己缺号，重连补齐。
            self.dropped = True


class EventBus:
    """一写多读的事件流。

    ``publish`` 是**同步**的：调用点在执行器的事件回调里（SDK 每吐一条消息就
    调一次），那个回调本身是同步的，为了推一条事件把它改成 async 会把
    ``on_event`` 的签名传染到整条链路上。同步入队在同一个事件循环线程里完全
    安全，也不会阻塞。
    """

    def __init__(self, buffer_size: int = DEFAULT_BUFFER) -> None:
        self._buffer: deque[Event] = deque(maxlen=buffer_size)
        self._subscribers: set[_Subscriber] = set()
        self._seq = 0

    @property
    def last_seq(self) -> int:
        return self._seq

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(self, type_: str, data: dict[str, Any]) -> Event:
        self._seq += 1
        event = Event(seq=self._seq, type=type_, data=data)
        self._buffer.append(event)
        for sub in self._subscribers:
            sub.offer(event)
        return event

    @contextlib.asynccontextmanager
    async def subscribe(self, after: int = 0) -> AsyncIterator[AsyncIterator[Event]]:
        """订一条流。先补 ``after`` 之后缓冲里还留着的，再接实时。

        补发和实时之间没有缝：订阅者在补发之前就已经挂进 ``_subscribers``，
        期间新来的事件进它的队列，补发时按 seq 去重。先补后订的话，这中间
        publish 的事件谁也收不到。
        """
        sub = _Subscriber()
        self._subscribers.add(sub)
        try:
            yield self._stream(sub, after)
        finally:
            self._subscribers.discard(sub)

    async def _stream(self, sub: _Subscriber, after: int) -> AsyncIterator[Event]:
        backlog = [e for e in self._buffer if e.seq > after]
        oldest = self._buffer[0].seq if self._buffer else self._seq + 1
        if after and after + 1 < oldest:
            # 缺的那段已经被挤出缓冲了，别假装补齐
            log.warning("订阅者落后太多，让它重拉全量", after=after, oldest=oldest)
            yield Event(seq=self._seq, type=EVENT_RESET, data={"reason": "backlog_lost"})
        elif not after:
            # 全新订阅：不回放历史（网关连上来会自己拉一次全量会话列表），
            # 只告诉它现在的位置，之后从这里开始接。
            backlog = []
        seen = 0
        for event in backlog:
            seen = event.seq
            yield event
        while True:
            event = await sub.queue.get()
            if sub.dropped:
                sub.dropped = False
                yield Event(
                    seq=event.seq, type=EVENT_RESET, data={"reason": "queue_overflow"}
                )
            if event.seq <= seen:
                continue  # 补发时已经给过了
            seen = event.seq
            yield event


def sse_frame(event: Event) -> bytes:
    """把一条事件编成 SSE 的一帧。

    ``id:`` 就是客户端断线重连要带回来的游标（``after=``）。``data`` 一定要
    压成单行 JSON：SSE 靠空行分帧、靠换行分字段，正文里混进一个真换行就是把
    一条事件劈成两半，对端解析出来的是半条 JSON。
    """
    payload = json.dumps(event.data, ensure_ascii=False, default=str)
    return f"id: {event.seq}\nevent: {event.type}\ndata: {payload}\n\n".encode("utf-8")
