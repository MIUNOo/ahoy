"""原生 App 的 WebSocket 接入。

替代 SIP + AudioSocket 那条链路：App 与网关直连一条 WSS，音频与控制信令
同走一条连接。一条连接，两种帧：

- **二进制帧**：裸 PCM，8kHz / 16bit / mono。M1 沿用电话链路的 8k —— 16k
  升级和火山 ASR/TTS 的采样率参数纠缠在一起，留到 M2 一并做。上行只在按住
  按钮期间到达，下行是 TTS 音频。
- **文本帧**：JSON，``type`` 字段区分：

  =========  =====================================  ===================================
  方向       消息                                   语义
  =========  =====================================  ===================================
  C→S        ``hello {token, device_token?}``        鉴权 + 上报 APNs 设备令牌（M4 才用）
  C→S        ``talk_start`` / ``talk_end``           按住说话按钮按下 / 松开
  C→S        ``hotkey {key}``                        1/2/3/5/0 等热键，等价于电话按键
  C→S        ``session_open {session_id, after_seq}`` 绑定这条连接的当前 agent 会话
  C→S        ``session_close``                       退出会话页，解绑（连接不断）
  C→S        ``permission {request_id, decision}``   权限按钮：allow / deny / allow_always
  C→S        ``answer {request_id, choice}``         回答 agent 的多选提问
  C→S        ``bye``                                 主动结束会话
  S→C        ``asr_partial {text}`` / ``asr_final``  实时字幕
  S→C        ``say_start {text}`` / ``say_end``      agent 回复的文字版，随 TTS 音频同步
  S→C        ``session_list {sessions}``             握手后的会话列表快照
  S→C        ``session_event {session}``             单个会话的状态变化（全量推）
  S→C        ``transcript {session_id, seq, event}`` 终端式逐条事件（只推当前会话）
  S→C        ``permission_request {...}``            agent 卡在一次要授权的调用上（全量推）
  S→C        ``task_event {task}``                   任务状态变化
  S→C        ``error {message}``                     鉴权失败等，紧接着关连接
  =========  =====================================  ===================================

``report``（M6）尚未接入，播报仍走 announcer 的轮询回拨。

**命名**：task-server 的 Session 在这里一律叫 ``agent_session``。本模块里的
"session"（:class:`~voice_gateway.session.CallSession`）说的是一通电话，两者
不是一回事，混着写会让每一处 ``session_id`` 都要先猜是哪一种。

:class:`~voice_gateway.session.CallSession` 只认 :class:`~voice_gateway.transport.Transport`，
所以这里的活是四件：把 WS 帧翻译成 ``TransportEvent``（:class:`WsTransport`）、
把控制帧交给 :class:`AppClient`（会话绑定与权限按钮）、把 task-server 的 SSE
扇给所有连接（:class:`EventHub`）、再按 ``__main__`` 里那套把 ASR / TTS /
:class:`~voice_gateway.dialog.DialogRouter` 拼起来跑一次会话。

独立进程，联调不需要 Asterisk：``python -m voice_gateway.ws_server``。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import signal
import uuid
from collections.abc import AsyncIterator, Callable

import structlog
import websockets
from websockets.asyncio.server import ServerConnection, serve

from .__main__ import DEFAULT_GREETING, configure_logging
from .asr import AsrSession, Transcript, credentials_from_settings as asr_credentials
from .config import settings
from .constants import BYTES_PER_FRAME
from .dialog import DialogRouter
from .registry import CallContext
from .session import CallSession
from .taskclient import AgentSession, ServerEvent, TaskClient, TaskServerError
from .transport import AudioIn, DtmfIn, TalkEnd, TalkStart, TransportEvent
from .tts import TtsClient, credentials_from_settings as tts_credentials

log = structlog.get_logger(__name__)

# 握手帧要在这么多秒内到，否则当作坏连接踢掉。
HANDSHAKE_TIMEOUT = 5.0

# 事件流断了之后隔多久重连。断线期间发生的事不会丢：重连时带 after=<seq>，
# 服务端把这中间的补齐（补不齐会先给一条 reset，见 EventHub._fanout）。
EVENT_RECONNECT_SECONDS = 2.0

# 走 AppClient 而不是 Transport 的控制帧。它们不是"通话里发生的事"，
# 和音频、按键不同路：会话绑定和权限按钮跟有没有在说话完全无关。
CONTROL_TYPES = frozenset(
    {"session_open", "session_close", "permission", "answer"}
)


class WsProtocolError(Exception):
    """收到不符合协议的帧。"""


def _text_frame(type_: str, **fields: object) -> str:
    return json.dumps({"type": type_, **fields}, ensure_ascii=False)


class WsConnection:
    """一路 App 通话的 WebSocket 连接：握手、收发、关闭。

    只管协议编解码与连接读写，语音处理全在 session.py。对应
    :class:`~voice_gateway.audiosocket.AudioSocketConnection` 在 SIP 链路里的角色。
    """

    def __init__(self, ws: ServerConnection) -> None:
        self._ws = ws
        self._closed = False
        # hello 帧带上来的 APNs 设备令牌，M4 回拨要用；M1 只是存着。
        self.device_token: str | None = None

    @property
    def peer(self) -> str:
        addr = self._ws.remote_address
        return f"{addr[0]}:{addr[1]}" if addr else "unknown"

    async def handshake(
        self, expected_token: str, *, timeout: float = HANDSHAKE_TIMEOUT
    ) -> None:
        """等第一帧，必须是 ``hello`` 且 token 对得上。

        ``expected_token`` 为空表示不校验（仅限本机联调）。校验失败抛
        :class:`WsProtocolError`，调用方负责回一帧 ``error`` 再关连接 ——
        对应 SIP 链路里的主叫白名单。
        """
        try:
            raw = await asyncio.wait_for(self._ws.recv(), timeout)
        except TimeoutError as exc:
            raise WsProtocolError("握手超时") from exc
        except websockets.ConnectionClosed as exc:
            raise WsProtocolError("握手期间连接被关闭") from exc

        if not isinstance(raw, str):
            raise WsProtocolError("握手帧必须是文本")
        try:
            msg = json.loads(raw)
        except ValueError as exc:
            raise WsProtocolError("握手帧不是合法 JSON") from exc
        if not isinstance(msg, dict) or msg.get("type") != "hello":
            raise WsProtocolError(f"期待 hello 帧，收到 {msg.get('type')!r}")
        if expected_token and msg.get("token") != expected_token:
            raise WsProtocolError("token 不匹配")

        token = msg.get("device_token")
        self.device_token = token if isinstance(token, str) and token else None

    async def messages(self) -> AsyncIterator[str | bytes]:
        """迭代握手之后的所有帧，直到对端关闭连接。"""
        try:
            async for raw in self._ws:
                yield raw
        except websockets.ConnectionClosed:
            return

    async def send_frame(self, pcm_frame: bytes) -> None:
        """发一个音频帧。连接已断则静默丢弃 —— 播放器逐帧推，不该因为对端
        先挂了就抛一串异常。"""
        if self._closed:
            return
        try:
            await self._ws.send(pcm_frame)
        except websockets.ConnectionClosed:
            self._closed = True

    async def send_text(self, type_: str, **fields: object) -> None:
        if self._closed:
            return
        try:
            await self._ws.send(_text_frame(type_, **fields))
        except websockets.ConnectionClosed:
            self._closed = True

    async def hangup(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(websockets.WebSocketException, OSError):
            await self._ws.close()


class WsTransport:
    """把 :class:`WsConnection` 适配成 session 面对的
    :class:`~voice_gateway.transport.Transport`。"""

    def __init__(self, conn: WsConnection, on_control=None) -> None:
        self._conn = conn
        # 会话绑定和权限按钮这类控制帧交给它。走同一个读循环而不是另开一个
        # 读者：一条 WS 只能有一个人在 recv，两个读者会互相抢帧。
        self._on_control = on_control
        # 二进制帧可能不是 20ms 对齐的。攒着，只吐整帧给 session ——
        # VAD 和 AudioSocket 路径一样期望 320 字节一帧。
        self._pcm = bytearray()

    async def events(self) -> AsyncIterator[TransportEvent]:
        async for raw in self._conn.messages():
            if isinstance(raw, bytes):
                self._pcm.extend(raw)
                while len(self._pcm) >= BYTES_PER_FRAME:
                    yield AudioIn(bytes(self._pcm[:BYTES_PER_FRAME]))
                    del self._pcm[:BYTES_PER_FRAME]
                continue

            try:
                msg = json.loads(raw)
            except ValueError:
                log.warning("WS 文本帧不是合法 JSON", raw=raw[:120])
                continue
            if not isinstance(msg, dict):
                log.warning("WS 文本帧不是对象", raw=raw[:120])
                continue

            kind = msg.get("type")
            if kind == "talk_start":
                yield TalkStart()
            elif kind == "talk_end":
                # 松手：把攒着的尾巴补齐一帧吐出去，别把最后几毫秒吞掉。
                if self._pcm:
                    tail = bytes(self._pcm) + b"\x00" * (
                        BYTES_PER_FRAME - len(self._pcm)
                    )
                    self._pcm.clear()
                    yield AudioIn(tail)
                yield TalkEnd()
            elif kind == "hotkey":
                key = str(msg.get("key", "")).strip()
                if key:
                    yield DtmfIn(key)
                else:
                    log.warning("hotkey 帧没带 key")
            elif kind in CONTROL_TYPES:
                if self._on_control is None:
                    log.warning("这条连接没接控制面，丢弃控制帧", type=kind)
                    continue
                # 控制帧不产生 TransportEvent：它们和"通话里发生了什么"无关。
                await self._on_control(msg)
            elif kind == "bye":
                log.info("App 主动结束会话")
                return
            elif kind == "hello":
                log.warning("握手之后又来一帧 hello，忽略")
            else:
                log.warning("未知的 WS 文本帧", type=kind)

    async def send_frame(self, pcm_frame: bytes) -> None:
        await self._conn.send_frame(pcm_frame)

    async def hangup(self) -> None:
        await self._conn.hangup()


class AppClient:
    """一条 App 连接的控制面：绑哪个 agent 会话、收哪些事件、按钮打回哪里。

    和 :class:`WsConnection` 分工明确：那个只管帧的收发，这个管协议语义。
    分开是为了能单测——控制面的每一条规则（只收当前会话的 transcript、
    session_event 全量推、按钮打到 request_id）都不需要 ASR/TTS 就能验。

    **只收当前会话的 transcript，但 session_event 和 permission_request 全量推。**
    终端页一次只看一个会话，混进别的会话的行就是串台；而列表页要看所有会话的
    状态和红点，漏推等于用户在列表上看不到"另一个会话在等你批准"。
    """

    def __init__(self, conn: WsConnection, tasks: TaskClient) -> None:
        self._conn = conn
        self._tasks = tasks
        self.agent_session_id: str | None = None
        # 绑定变化时通知外面（run_session 用它把 DialogRouter 也对准同一个
        # 会话）。控制面和对话路由是两个对象，不接这根线的话，App 明明
        # session_open 到了 A，说出口的话却派到了别的会话里。
        self.on_bind: Callable[[str], None] | None = None
        # 已经发给 App 的最大 transcript seq。断线重连、事件流 reset 之后
        # 都从它往下补。
        self.last_seq = 0

    # ── 下行 ────────────────────────────────────────────

    async def send_session_list(self) -> None:
        """握手之后的第一帧：会话列表快照。App 首页那一屏。"""
        try:
            sessions = await self._tasks.list_agent_sessions()
        except TaskServerError as exc:
            log.warning("拉会话列表失败", error=str(exc))
            await self._conn.send_text("error", message=f"取会话列表失败：{exc}")
            return
        await self._conn.send_text(
            "session_list", sessions=[s.as_dict() for s in sessions]
        )

    async def send_pending_permissions(self) -> None:
        """把此刻还挂着的权限请求补给刚连上来的这个 App。

        权限请求只在发生的那一刻推一次。App 是后连上来的（或者刚重连），
        那一刻它不在，于是屏幕上一个按钮都没有——而模型正阻塞在那次调用上
        等人，谁也不会再问一遍。补这一发是"按钮必达"在断线场景下的兜底。
        """
        try:
            requests = await self._tasks.pending_permissions()
        except TaskServerError as exc:
            log.warning("拉挂着的权限请求失败", error=str(exc))
            return
        for request in requests:
            await self._conn.send_text("permission_request", **request)

    async def bind(self, agent_session: AgentSession, after_seq: int = 0) -> None:
        """把这条连接绑到一个 agent 会话上，并补齐它的 transcript。

        ``after_seq`` 是 App 手上已有的最大 seq —— 重连时带回来，只补漏掉的
        那几条，不用整段重传（一个会话的 transcript 可能上千行）。
        """
        self.agent_session_id = agent_session.id
        self.last_seq = after_seq
        if self.on_bind is not None:
            self.on_bind(agent_session.id)
        # bound=True 把"这是你刚绑上的那个"和"某个会话状态变了"区分开。
        # 不标的话客户端只能猜（比如"session_open 之后的第一条"），而列表页上
        # 别的会话随时可能在这中间变状态，猜错就绑错了页面。
        await self._conn.send_text(
            "session_event", session=agent_session.as_dict(), bound=True
        )
        await self._catch_up()

    async def _catch_up(self) -> None:
        if not self.agent_session_id:
            return
        try:
            events = await self._tasks.agent_session_transcript(
                self.agent_session_id, after=self.last_seq
            )
        except TaskServerError as exc:
            log.warning("补 transcript 失败", error=str(exc))
            return
        for event in events:
            await self._send_transcript(event)

    async def _send_transcript(self, event: dict) -> None:
        seq = int(event.get("seq") or 0)
        if seq <= self.last_seq:
            return  # 补齐和实时流会重叠，按 seq 去重
        self.last_seq = seq
        await self._conn.send_text(
            "transcript",
            session_id=self.agent_session_id,
            seq=seq,
            event={
                "kind": event.get("kind"),
                "ts": event.get("ts"),
                "task_id": event.get("task_id"),
                "payload": event.get("payload") or {},
            },
        )

    async def deliver(self, event: ServerEvent) -> None:
        """把 task-server 的一条事件推给这个 App。"""
        if event.type == "transcript":
            if event.data.get("session_id") != self.agent_session_id:
                return
            await self._send_transcript(event.data)
        elif event.type == "session":
            await self._conn.send_text("session_event", session=event.data)
        elif event.type == "permission_request":
            await self._conn.send_text("permission_request", **event.data)
        elif event.type == "task":
            await self._conn.send_text("task_event", task=event.data)
        elif event.type == "reset":
            # 事件流断得太久，补不齐了。重新拉全量而不是装作没事——装作没事
            # 的后果是会话页永远停在一个不存在的状态上。
            log.warning("事件流要求重拉全量", 原因=event.data.get("reason"))
            await self.resync()

    async def resync(self) -> None:
        await self.send_session_list()
        await self._catch_up()
        await self.send_pending_permissions()

    # ── 上行：控制帧 ────────────────────────────────────

    async def handle_control(self, msg: dict) -> None:
        kind = msg.get("type")
        try:
            if kind == "session_open":
                await self._open(msg)
            elif kind == "session_close":
                self._close()
            elif kind == "permission":
                await self._permission(msg)
            elif kind == "answer":
                await self._answer(msg)
        except TaskServerError as exc:
            log.warning("控制帧处理失败", type=kind, error=str(exc))
            # 不关连接：这不是握手失败，是一次操作没成功。关掉的话用户会
            # 以为整条链路断了，而其实再按一次就好。
            await self._conn.send_text("error", message=str(exc))

    async def _open(self, msg: dict) -> None:
        """``session_open{session_id | "new" | "latest", workdir?, after_seq?}``"""
        target = str(msg.get("session_id") or "latest")
        after_seq = int(msg.get("after_seq") or 0)
        if target == "new":
            agent_session = await self._tasks.create_agent_session(
                workdir=msg.get("workdir") or None
            )
        elif target == "latest":
            sessions = await self._tasks.list_agent_sessions()
            agent_session = (
                sessions[0]
                if sessions
                else await self._tasks.create_agent_session(
                    workdir=msg.get("workdir") or None
                )
            )
        else:
            agent_session = await self._tasks.get_agent_session(target)
        log.info(
            "App 绑定会话",
            agent_session=agent_session.id,
            title=agent_session.title,
            after_seq=after_seq,
        )
        await self.bind(agent_session, after_seq)

    def _close(self) -> None:
        """``session_close``：App 退出了会话页，别再往这条连接上推它的 transcript。

        **只解绑，不断连接**：连接是 App 级的，断了就收不到别的会话的状态
        变化，列表页会停在过期的快照上（见 ``AppModel.leaveSession``）。
        在 M5 之前退出会话页只清 App 侧状态，服务端照推不误、App 收到再丢掉 ——
        一个跑得正欢的会话每秒能推十几条，全是白花的带宽和解码。

        ``last_seq`` 一并归零：下次进哪个会话还不知道，留着上一个会话的号会让
        新会话的 ``_send_transcript`` 把前面的行当成"已经发过"直接吞掉。App
        自己在 ``session_open`` 里带 ``after_seq``，那才是权威的补齐游标。

        DialogRouter 的绑定**不动**。它管的是"说出口的话派到哪个会话"，
        而这一刻用户已经不在会话页上了，没有话可说；真要再说话必然先经过
        一次 ``session_open``，那时会重新对准。
        """
        if self.agent_session_id is None:
            return
        log.info("App 退出会话页，停推 transcript", agent_session=self.agent_session_id)
        self.agent_session_id = None
        self.last_seq = 0

    async def _permission(self, msg: dict) -> None:
        request_id = str(msg.get("request_id") or "")
        decision = str(msg.get("decision") or "")
        if not request_id or decision not in ("allow", "deny", "allow_always"):
            await self._conn.send_text("error", message="permission 帧缺 request_id 或 decision")
            return
        log.info("App 权限按钮", request=request_id, decision=decision)
        await self._tasks.decide_permission(request_id, decision)

    async def _answer(self, msg: dict) -> None:
        request_id = str(msg.get("request_id") or "")
        choice = msg.get("choice")
        if not request_id or choice in (None, ""):
            await self._conn.send_text("error", message="answer 帧缺 request_id 或 choice")
            return
        log.info("App 回答提问", request=request_id, choice=choice)
        await self._tasks.answer_permission(request_id, choice)


class EventHub:
    """一条 SSE 订阅，扇给所有 App 连接。

    **只订一条**：每来一个连接就开一条 SSE 是纯浪费——事件内容完全一样，
    "谁该收哪条"的过滤规则在扇出这一侧（见 :meth:`AppClient.deliver`）。

    断线自己重连，带 ``after=<最后拿到的 seq>``，服务端补齐这中间的。
    """

    def __init__(self, tasks: TaskClient) -> None:
        self._tasks = tasks
        self._clients: set[AppClient] = set()
        self._after = 0
        self._task: asyncio.Task | None = None

    @property
    def clients(self) -> set[AppClient]:
        return self._clients

    def add(self, client: AppClient) -> None:
        self._clients.add(client)

    def discard(self, client: AppClient) -> None:
        self._clients.discard(client)

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_forever(), name="event-hub")
        return self._task

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._tasks.aclose()

    async def run_forever(self) -> None:
        while True:
            try:
                async for event in self._tasks.events(self._after):
                    await self._fanout(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("事件流断开，稍后重连", error=str(exc), after=self._after)
            await asyncio.sleep(EVENT_RECONNECT_SECONDS)

    async def _fanout(self, event: ServerEvent) -> None:
        if event.seq <= self._after and event.type != "reset":
            # 号往回走了：只可能是 task-server 重启过（它的全局 seq 是进程内
            # 计数）。这时我们手上的游标毫无意义，让所有连接重拉一次全量。
            log.info("task-server 像是重启过，重拉全量", 旧游标=self._after, 新号=event.seq)
            self._after = event.seq
            for client in list(self._clients):
                await client.resync()
            return
        self._after = event.seq
        for client in list(self._clients):
            try:
                await client.deliver(event)
            except Exception:
                # 一个连接炸了不该连累其它连接收不到事件
                log.exception("推送事件失败", type=event.type)


# 进程内唯一的事件扇出。
#
# 全局的理由：它对应"这个网关进程和 task-server 之间的那一条 SSE"，天然是
# 单例；挂在每条连接上就会变成 N 条订阅。惰性创建是因为它要 asyncio 任务，
# 而模块导入时还没有事件循环。
_hub: EventHub | None = None


def event_hub() -> EventHub:
    global _hub
    if _hub is None:
        _hub = EventHub(TaskClient(settings.task_server_url))
        _hub.start()
    return _hub


def _notifiers(conn: WsConnection):
    """session 的三个字幕钩子 → S→C 文本帧。抽出来单独可测，不必拖上 VAD。"""

    async def on_asr(t: Transcript) -> None:
        await conn.send_text("asr_final" if t.definite else "asr_partial", text=t.text)

    async def on_say_start(text: str) -> None:
        await conn.send_text("say_start", text=text)

    async def on_say_end() -> None:
        await conn.send_text("say_end")

    return on_asr, on_say_start, on_say_end


def _make_session(
    conn: WsConnection,
    asr: AsrSession,
    tts: TtsClient,
    router: DialogRouter,
    context: CallContext,
    on_control=None,
) -> CallSession:
    on_asr, on_say_start, on_say_end = _notifiers(conn)
    return CallSession(
        WsTransport(conn, on_control=on_control),
        context,
        asr=asr,
        tts=tts,
        # 不跑 VAD：这条路上「开口了没」和「说完了没」都由按钮直接给出，
        # 没有需要靠声学去猜的东西。电话链路照旧。
        vad=None,
        responder=router,
        dtmf_handler=router.handle_dtmf,
        # **不在这里问候**。CallSession 一起来就念的话，那一刻 App 还停在
        # 会话列表页 —— 二进制帧到了没人放，用户从头到尾没听见「你好，我在」。
        # 语义上这句话属于「进了会话」，所以挪到第一次 session_open 绑定成功
        # 之后再说（见 run_session 里的 bound()）。
        greeting="",
        on_asr=on_asr,
        on_say_start=on_say_start,
        on_say_end=on_say_end,
        # 松手补静音的时长要盖过 ASR 的 end_window，多给 300ms 余量。
        ptt_endpoint_seconds=settings.volc_asr_end_window_ms / 1000 + 0.3,
    )


async def run_session(conn: WsConnection) -> None:
    """握手通过之后，为这条连接跑一次完整会话。"""
    call_uuid = str(uuid.uuid4())
    context = CallContext(
        call_uuid=call_uuid,
        channel_id=f"ws-{call_uuid[:8]}",
        # 主叫号码这条链路没有，先用设备令牌占位（M4 之后可换成账号标识）。
        caller_number=conn.device_token or "app",
        direction="inbound",
    )
    clog = log.bind(uuid=call_uuid, peer=conn.peer)
    clog.info("App 会话开始")

    tasks = TaskClient(settings.task_server_url)
    hub = event_hub()
    client = AppClient(conn, tasks)
    hub.add(client)
    try:
        # 握手之后的第一帧就是会话列表：App 首页要立刻有东西可显示，
        # 而不是先白一屏再等它自己去问。
        await client.send_session_list()
        # 连上来的时候可能已经有东西在等人按了。不补这一发，模型会一直
        # 阻塞在那次调用上，而屏幕上什么都没有。
        await client.send_pending_permissions()
        async with (
            AsrSession(
                asr_credentials(settings),
                end_window_size_ms=settings.volc_asr_end_window_ms,
                force_to_speech_time_ms=settings.volc_asr_force_to_speech_ms,
            ) as asr,
            TtsClient(
                tts_credentials(settings),
                voice=settings.volc_tts_voice_type,
                speed_ratio=settings.volc_tts_speed_ratio,
                response_timeout=settings.volc_tts_response_timeout,
            ) as tts,
        ):
            router = DialogRouter(tasks, context.caller_number)
            session = _make_session(
                conn, asr, tts, router, context, on_control=client.handle_control
            )
            # 问候语的任务。留着引用有两个用处：不留的话 asyncio 只持弱引用，
            # 任务可能在念完前被回收；连接断了也要把它取消掉，否则 run_session
            # 已经返回了还有人在往一条死连接上推音频。
            greeting_task: asyncio.Task | None = None

            def bound(agent_session_id: str) -> None:
                nonlocal greeting_task
                # 之后这条连接派的活都归这个会话
                router.agent_session_id = agent_session_id
                # 只问候第一次。换会话（列表页点进另一个）也走这条路，
                # 每换一次说一遍「你好，我在」就成了复读机。
                if greeting_task is not None:
                    return
                greeting_task = asyncio.create_task(
                    session.say(DEFAULT_GREETING), name="ws-greeting"
                )

            client.on_bind = bound

            async def on_agent_session(agent_session_id: str) -> None:
                """App 没发 session_open 就派活时，服务端替它选了一个会话。

                回一帧告诉它绑到了哪个——不然它的终端页不知道该订哪条
                transcript，会一直空着。
                """
                if client.agent_session_id == agent_session_id:
                    return
                with contextlib.suppress(TaskServerError):
                    await client.bind(await tasks.get_agent_session(agent_session_id))

            router.on_agent_session = on_agent_session
            # 和电话侧一致：每次会话开始先拉一遍待决策，上通电话没批完的
            # 这通还能接着按。
            await router.arm()
            try:
                await session.run()
            finally:
                if greeting_task is not None and not greeting_task.done():
                    greeting_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await greeting_task
    finally:
        hub.discard(client)
        await tasks.aclose()
        clog.info("App 会话结束")


async def _handle(ws: ServerConnection) -> None:
    conn = WsConnection(ws)
    log.info("WS 连接建立", peer=conn.peer)
    try:
        await conn.handshake(settings.ws_auth_token)
    except WsProtocolError as exc:
        log.warning("WS 握手失败", peer=conn.peer, error=str(exc))
        with contextlib.suppress(Exception):
            await conn.send_text("error", message=str(exc))
            await ws.close(code=4001, reason="handshake failed")
        return

    log.info("WS 握手通过", peer=conn.peer, 带设备令牌=bool(conn.device_token))
    try:
        await run_session(conn)
    except Exception as exc:
        # 光关连接的话，客户端只看到一次无缘由的断线 —— 实测最常见的原因是
        # 火山凭据不对（ASR 握手 401），不说出来只能去翻网关日志。
        log.exception("WS 会话异常终止", peer=conn.peer)
        with contextlib.suppress(Exception):
            await conn.send_text("error", message=f"会话异常：{exc}")
    finally:
        with contextlib.suppress(Exception):
            await ws.close()


async def serve_forever(host: str, port: int) -> None:
    if not settings.volc_app_id or not settings.volc_access_token:
        log.error("未配置火山引擎凭据，语音功能不可用")
        raise SystemExit(1)

    async with serve(_handle, host, port):
        log.info(
            "WS 已监听",
            host=host,
            port=port,
            鉴权="on" if settings.ws_auth_token else "off",
        )
        await asyncio.Future()  # 一直跑到进程被取消


async def _run(host: str, port: int) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    serve_task = asyncio.create_task(serve_forever(host, port), name="ws-gateway")
    stop_task = asyncio.create_task(stop.wait(), name="stop-signal")
    done, pending = await asyncio.wait(
        {serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    for task in done:
        if task is serve_task:
            task.result()  # 让异常浮出来
    log.info("WS 网关已停止")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m voice_gateway.ws_server",
        description=(
            "原生 App 的 WebSocket 接入。默认值来自 .env（WS_HOST / WS_PORT / "
            "WS_AUTH_TOKEN），命令行只用来临时改监听地址。"
        ),
    )
    parser.add_argument("--host", default=settings.ws_host, help="监听地址（默认 %(default)s）")
    parser.add_argument(
        "--port", type=int, default=settings.ws_port, help="监听端口（默认 %(default)s）"
    )
    return parser.parse_args(argv)


def main() -> None:
    args = _parse_args()
    configure_logging(settings.log_level)
    try:
        asyncio.run(_run(args.host, args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
