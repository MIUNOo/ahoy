"""voice-gateway 进程入口。

同时跑两个循环：

- **AudioSocket 服务端** —— 接受 Asterisk 送来的媒体连接
- **ARI 事件循环** —— 接管进入 Stasis 的通道，鉴权后分配 UUID 交给 AudioSocket

两者通过 :class:`~voice_gateway.registry.CallRegistry` 用 UUID 对接。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from pathlib import Path

import structlog

from .announcer import AnnouncementDispatcher
from .ari import AriClient, AriError, parse_stasis_start
from .asr import AsrSession, credentials_from_settings as asr_credentials
from .audiosocket import AudioSocketConnection, ProtocolError, start_server
from .config import settings
from .dialog import DialogRouter
from .registry import CallContext, CallRegistry
from .session import CallSession
from .taskclient import TaskClient, TaskServerError

DEFAULT_GREETING = "你好，我在。有什么要我做的？"

# 补报积压时最多一口气念几条。念太多用户根本记不住，剩下的让他问进度。
MAX_SPOKEN_BACKLOG = 2
from .tts import TtsClient, credentials_from_settings as tts_credentials
from .vad import VoiceActivityDetector

log = structlog.get_logger(__name__)


def configure_logging(level: str) -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level.upper())
    # 每通电话都有成百上千次 ARI 调用和 websocket 帧，这些库的 INFO 日志会把
    # 真正有用的信息淹掉（实测十分钟刷出 1.1MB）。
    for noisy in ("httpx", "httpcore", "websockets", "websockets.client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="%H:%M:%S"),
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelName(level.upper())
        ),
        cache_logger_on_first_use=True,
    )


class Gateway:
    def __init__(self) -> None:
        self.registry = CallRegistry()
        self.ari = AriClient(
            settings.ari_url,
            settings.ari_user,
            settings.ari_password,
            app_name="speech2agent",
        )
        self.tasks = TaskClient(settings.task_server_url)
        self.announcer = AnnouncementDispatcher(
            self.tasks, self.ari, extension=settings.sip_user_ext
        )

    # ── AudioSocket 侧 ──────────────────────────────────

    async def handle_media(self, conn: AudioSocketConnection) -> None:
        try:
            call_uuid = await conn.handshake()
        except (ProtocolError, asyncio.TimeoutError) as exc:
            log.warning("AudioSocket 握手失败", peer=conn.peer, error=str(exc))
            return

        context = await self.registry.claim(call_uuid)
        if context is None:
            # UUID 对不上说明这条连接不是我们经 ARI 放行的，直接挂掉。
            log.warning("拒绝身份不明的媒体连接", uuid=call_uuid, peer=conn.peer)
            await conn.hangup()
            return

        vad = VoiceActivityDetector(
            start_threshold=settings.vad_start_threshold,
            end_threshold=settings.vad_end_threshold,
            start_windows=settings.vad_start_windows,
            min_silence_ms=settings.vad_min_silence_ms,
        )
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
                ) as tts,
            ):
                router = DialogRouter(self.tasks, context.caller_number)
                greeting, after_greeting = await self._opening(context, router)
                session = CallSession(
                    conn,
                    context,
                    asr=asr,
                    tts=tts,
                    vad=vad,
                    responder=router,
                    greeting=greeting,
                    after_greeting=after_greeting,
                    answer_delay_seconds=settings.answer_delay_seconds,
                    recordings_dir=settings.recordings_path,
                    barge_in_enabled=settings.barge_in_enabled,
                )
                await session.run()
        except Exception:
            log.exception("会话异常终止", uuid=call_uuid)
            with contextlib.suppress(Exception):
                await conn.hangup()

    async def _inbound_opening(self):
        """呼入的开场白。

        有回拨没打通的结果就在这里补上 —— 软电话退到后台时打不进去，
        试满次数后就不再骚扰，改成等用户主动打来时告诉他。
        """
        undelivered = await self.announcer.undelivered()
        if not undelivered:
            return DEFAULT_GREETING, None

        spoken = [item.announcement for item in undelivered[:MAX_SPOKEN_BACKLOG]]
        parts = [f"有 {len(undelivered)} 条结果之前没打通，现在告诉你。", *spoken]
        if len(undelivered) > MAX_SPOKEN_BACKLOG:
            parts.append(f"还有 {len(undelivered) - MAX_SPOKEN_BACKLOG} 条，问我进度就行。")

        told = [item.task_id for item in undelivered[:MAX_SPOKEN_BACKLOG]]

        async def mark_told() -> None:
            for task_id in told:
                await self.tasks.mark_announced(task_id)
            log.info("补报未送达结果已销账", count=len(told))

        return " ".join(parts), mark_told

    async def _opening(self, context: CallContext, router: DialogRouter):
        """决定这通电话的开场白，以及念完之后要做什么。

        呼入是问候语；回电播报则把播报稿当开场白 —— 走同一条路径，所以用户
        听完可以直接追问，而不是被单向通知完就挂掉。
        """
        if not context.is_announcement or context.task_id is None:
            return await self._inbound_opening()

        try:
            task = await self.tasks.get_task(context.task_id)
        except TaskServerError as exc:
            log.warning("取播报稿失败", task=context.task_id, error=str(exc))
            return "我这边有个任务有结果了，但详情没取到。", None

        # 待确认的任务：播报完就等用户口头放行，这样接下来的「可以」才算数
        if task.status == "needs_confirm":
            router.expect_confirmation(task.task_id)

        task_id = task.task_id

        async def mark_done() -> None:
            # 念完才销账。没接通或播放失败时不会走到这里，任务留在队列里重试。
            await self.tasks.mark_announced(task_id)
            log.info("播报已销账", task=task_id)

        return task.announcement, mark_done

    # ── ARI 侧 ──────────────────────────────────────────

    async def run_ari_loop(self) -> None:
        async for event in self.ari.events():
            call = parse_stasis_start(event)
            if call is None:
                continue
            try:
                await self._admit(call)
            except AriError:
                log.exception("接管通道失败", channel=call.channel_id)

    async def _admit(self, call) -> None:
        """鉴权并把通道交给 AudioSocket。"""
        direction = "outbound" if call.is_outbound_announcement else "inbound"

        # 呼入必须过主叫白名单。呼出是我们自己发起的，无需鉴权。
        allowed = settings.allowed_callers
        if direction == "inbound" and allowed and call.caller_number not in allowed:
            log.warning(
                "拒接白名单外的来电",
                caller=call.caller_number,
                channel=call.channel_id,
            )
            await self.ari.hangup(call.channel_id)
            return

        call_uuid = await self.ari.hand_off_to_audiosocket(call.channel_id)
        self.registry.register(
            CallContext(
                call_uuid=call_uuid,
                channel_id=call.channel_id,
                caller_number=call.caller_number,
                direction=direction,
                task_id=call.task_id,
            )
        )

    # ── 生命周期 ────────────────────────────────────────

    async def serve(self) -> None:
        if not settings.volc_app_id or not settings.volc_access_token:
            log.error("未配置火山引擎凭据，语音功能不可用")
            raise SystemExit(1)

        try:
            info = await self.ari.info()
            log.info(
                "已连上 Asterisk",
                version=info.get("system", {}).get("version", "unknown"),
            )
        except AriError as exc:
            log.error("连接 Asterisk 失败，请检查 ARI 凭据与服务状态", error=str(exc))
            raise

        server = await start_server(
            self.handle_media, settings.audiosocket_host, settings.audiosocket_port
        )
        log.info(
            "AudioSocket 已监听",
            host=settings.audiosocket_host,
            port=settings.audiosocket_port,
        )

        ari_task = asyncio.create_task(self.run_ari_loop(), name="ari-events")
        announce_task = asyncio.create_task(
            self.announcer.run_forever(), name="announcer"
        )
        try:
            async with server:
                await ari_task
        finally:
            for task in (announce_task, ari_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await self.aclose()

    async def aclose(self) -> None:
        await self.ari.aclose()
        await self.tasks.aclose()


async def _run() -> None:
    gateway = Gateway()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    serve_task = asyncio.create_task(gateway.serve(), name="gateway")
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
            task.result()  # 让 serve 里的异常浮出来
    log.info("网关已停止")


def main() -> None:
    configure_logging(settings.log_level)
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
