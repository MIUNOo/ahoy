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
  C→S        ``bye``                                 主动结束会话
  S→C        ``asr_partial {text}`` / ``asr_final``  实时字幕
  S→C        ``say_start {text}`` / ``say_end``      agent 回复的文字版，随 TTS 音频同步
  S→C        ``error {message}``                     鉴权失败等，紧接着关连接
  =========  =====================================  ===================================

``task_event`` / ``report``（M3 / M4）尚未接入。

:class:`~voice_gateway.session.CallSession` 只认 :class:`~voice_gateway.transport.Transport`，
所以这里的活是三件：把 WS 帧翻译成 ``TransportEvent``（:class:`WsTransport`）、
把 session 的字幕钩子翻译成 S→C 文本帧、再按 ``__main__`` 里那套把 ASR / TTS /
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
from collections.abc import AsyncIterator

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
from .taskclient import TaskClient
from .transport import AudioIn, DtmfIn, TalkEnd, TalkStart, TransportEvent
from .tts import TtsClient, credentials_from_settings as tts_credentials

log = structlog.get_logger(__name__)

# 握手帧要在这么多秒内到，否则当作坏连接踢掉。
HANDSHAKE_TIMEOUT = 5.0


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

    def __init__(self, conn: WsConnection) -> None:
        self._conn = conn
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
) -> CallSession:
    on_asr, on_say_start, on_say_end = _notifiers(conn)
    return CallSession(
        WsTransport(conn),
        context,
        asr=asr,
        tts=tts,
        # 不跑 VAD：这条路上「开口了没」和「说完了没」都由按钮直接给出，
        # 没有需要靠声学去猜的东西。电话链路照旧。
        vad=None,
        responder=router,
        dtmf_handler=router.handle_dtmf,
        greeting=DEFAULT_GREETING,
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
    try:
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
            # 和电话侧一致：每次会话开始先拉一遍待决策，上通电话没批完的
            # 这通还能接着按。
            await router.arm()
            session = _make_session(conn, asr, tts, router, context)
            await session.run()
    finally:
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
