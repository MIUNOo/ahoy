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
from collections.abc import Awaitable, Callable
from pathlib import Path

import structlog

from .announcer import AnnouncementDispatcher
from .ari import AriClient, AriError, parse_dtmf, parse_stasis_start
from .asr import AsrSession, credentials_from_settings as asr_credentials
from .audiosocket import AudioSocketConnection, ProtocolError, start_server
from .config import settings
from .dialog import HOTKEY_HELP, DialogRouter
from .registry import CallContext, CallRegistry
from .session import CallSession
from .taskclient import PendingDecision, TaskClient, TaskServerError
from .tts import TtsClient, credentials_from_settings as tts_credentials
from .vad import VoiceActivityDetector

DEFAULT_GREETING = "你好，我在。有什么要我做的？"

# 补报积压时最多一口气念几条。念太多用户根本记不住，剩下的让他问进度。
MAX_SPOKEN_BACKLOG = 2

# 汇报的结束语。电话里没有进度条，用户分不清"念完了"和"线路断了" ——
# 这次反馈的"有的时候在汇报中途就结束"里，有一部分其实是正常念完的短汇报。
REPORT_DONE = "汇报完毕。"


def finish_report(text: str) -> str:
    """给汇报稿加上结束语。已经有了就不再叠加。"""
    text = text.strip()
    if not text:
        return REPORT_DONE
    if text.endswith(REPORT_DONE):
        return text
    return f"{text} {REPORT_DONE}"


log = structlog.get_logger(__name__)

# task-server 里三种"等用户拍板"的状态到 decision_announcement 用的 kind
# 的映射，和 task_server/api.py 的 _DECISION_KIND 是同一套值。用字典而不是
# if/elif 链，理由也一样：漏映射一种新状态时 ``.get()`` 返回 ``None``，
# 播报就会落到终态兜底分支，不会悄悄把新的停顿类型糊弄成老文案。
_WAITING_KIND = {
    "needs_confirm": "confirm",
    "needs_plan": "plan",
    "needs_choice": "choice",
}


def decision_announcement(decision: PendingDecision) -> str:
    """把一个待决策拼成能念的播报稿。

    每个数字的含义都逐个念出来，不用 HOTKEY_HELP 那种固定串 —— 按键含义
    是随决策类型变的（choice 挂着时 1234 临时变成选项），用户记不住这张
    动态表，也不该记。三种 kind 都在这里收口，念完都要签上 REPORT_DONE：
    电话里没有进度条，用户分不清"念完了"和"线路断了"。
    """
    if decision.kind == "choice":
        if not decision.options:
            # 正常的 choice 决策服务端至少会给一个选项——options 为空说明
            # 调用方（_opening()）没能拿到这次播报对应任务的完整决策（比如
            # 队首另有别的任务在冷却重试），只好用摘要拼了个空壳。这时绝不能
            # 摆出"选一个"的架势却一个选项都报不出来，也不能引导按 0 重听——
            # 重听只会听到同样残缺的这句，是死胡同。明说发生了什么、该怎么办。
            return finish_report(
                f"{decision.prompt} 有其他任务排在前面，这个选项暂时报不全，稍后再打给我。"
            )
        keys = "，".join(
            f"按 {i} 选{option}" for i, option in enumerate(decision.options, 1)
        )
        return finish_report(f"{decision.prompt} {keys}，按 0 重听。")
    if decision.kind == "plan":
        return finish_report(
            f"计划好了。{decision.prompt} 按 1 批准执行，按 7 听完整计划，按 2 否决。"
        )
    # confirm：1/2 就是通用意义上的批准/否决，没有专属措辞，念通用按键表即可。
    return finish_report(f"{decision.prompt} {HOTKEY_HELP}")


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
        # 按键从 ARI 事件流来（AudioSocket 不传 DTMF），需要按通道找到对应会话
        self._dtmf_handlers: dict[str, Callable[[str], Awaitable[str | None]]] = {}
        self._dtmf_tasks: list[asyncio.Task] = []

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
                greeting, after_greeting, is_report = await self._opening(
                    context, router
                )
                session = CallSession(
                    conn,
                    context,
                    asr=asr,
                    tts=tts,
                    vad=vad,
                    responder=router,
                    dtmf_handler=router.handle_dtmf,
                    greeting=greeting,
                    after_greeting=after_greeting,
                    greeting_is_report=is_report,
                    answer_delay_seconds=settings.answer_delay_seconds,
                    recordings_dir=settings.recordings_path,
                    barge_in_enabled=settings.barge_in_enabled,
                )
                # 按键从 ARI 事件流来，需要按通道号找回这一路会话
                self._dtmf_handlers[context.channel_id] = session.on_dtmf
                try:
                    await session.run()
                finally:
                    self._dtmf_handlers.pop(context.channel_id, None)
        except Exception:
            log.exception("会话异常终止", uuid=call_uuid)
            with contextlib.suppress(Exception):
                await conn.hangup()

    async def _auto_on(self) -> bool:
        try:
            return await self.tasks.auto_enabled()
        except TaskServerError:
            return False

    async def _inbound_opening(self, router: DialogRouter, waiting: int):
        """呼入的开场白。

        两件事要在这里补上：等你确认的任务，以及回拨没打通的结果。软电话退到
        后台时打不进去，试满次数后就不再骚扰，改成等用户主动打来时说。
        """
        undelivered = await self.announcer.undelivered()
        # 自动批准没有到期时间，很容易忘了它开着 —— 每通电话都提醒一次
        auto_note = " 提醒一下，自动批准还开着。" if await self._auto_on() else ""

        if waiting and not undelivered:
            return (
                f"有 {waiting} 个任务在等你确认。{HOTKEY_HELP}{auto_note}",
                None,
                False,
            )

        if not undelivered:
            return DEFAULT_GREETING + auto_note, None, False

        spoken = [item.announcement for item in undelivered[:MAX_SPOKEN_BACKLOG]]
        parts = [f"有 {len(undelivered)} 条结果之前没打通，现在告诉你。", *spoken]
        if len(undelivered) > MAX_SPOKEN_BACKLOG:
            parts.append(f"还有 {len(undelivered) - MAX_SPOKEN_BACKLOG} 条，问我进度就行。")
        if waiting:
            parts.append(f"另外有 {waiting} 个任务在等你确认。{HOTKEY_HELP}")
        if auto_note:
            parts.append(auto_note.strip())

        told = [item.task_id for item in undelivered[:MAX_SPOKEN_BACKLOG]]

        async def mark_told() -> None:
            for task_id in told:
                await self.tasks.mark_announced(task_id)
            log.info("补报未送达结果已销账", count=len(told))

        # 补报也是汇报：同样不许被打断，同样要有结束语
        return finish_report(" ".join(parts)), mark_told, True

    async def _opening(self, context: CallContext, router: DialogRouter):
        """决定这通电话的开场白、念完之后要做什么、以及它算不算一段汇报。

        呼入是问候语；回电播报则把播报稿当开场白 —— 走同一条路径，所以用户
        听完可以直接追问，而不是被单向通知完就挂掉。

        第三个返回值决定播放期间是否封锁指令。只有汇报封锁：普通问候语也封的话，
        会把用户抢答的指令吞掉。
        """
        # 每通电话都先问服务端有没有在等确认的。这一步是必须的：待确认状态
        # 一度只活在发起回拨的那次通话里，用户挂断重拨就再也批准不了。
        waiting = await router.arm()

        if not context.is_announcement or context.task_id is None:
            return await self._inbound_opening(router, waiting)

        try:
            task = await self.tasks.get_task(context.task_id)
        except TaskServerError as exc:
            log.warning("取播报稿失败", task=context.task_id, error=str(exc))
            return finish_report("我这边有个任务有结果了，但详情没取到。"), None, True

        task_id = task.task_id

        async def mark_done() -> None:
            # 念完才销账。没接通或播放失败时不会走到这里，任务留在队列里重试。
            await self.tasks.mark_announced(task_id)
            log.info("播报已销账", task=task_id)

        kind = _WAITING_KIND.get(task.status)
        if kind is not None:
            # 三种停顿（confirm/plan/choice）共用这一条路径，播报结构一样，
            # 只是措辞不同 —— 不为它们各开一条平行分支。
            #
            # 优先用 arm() 从 /pending-decision 拉到的 PendingDecision（带着
            # 完整的 options），前提是它确实指向这条正在播报的任务——服务端
            # 那个接口只报"最早的那一个"，如果这次播报的不是队首（比如队首
            # 那个正在冷却重试），这里退化成只用 task.announcement 当 prompt，
            # 选项念不全也好过完全不提示。
            if router.pending is not None and router.pending.task_id == task_id:
                decision = router.pending
            else:
                decision = PendingDecision(
                    kind=kind, task_id=task_id, prompt=task.announcement,
                    options=(), count=1,
                )
                # 把 router 对准这条正在播报的决策：回拨接通后用户按键，
                # 按键表（hotkeys_for）要看的就是 router.pending.kind。arm()
                # 拉到的那份（上面 if 分支）已经是同一个对象，不用重新赋值。
                router.pending = decision
            return decision_announcement(decision), mark_done, True

        return finish_report(task.announcement), mark_done, True

    # ── ARI 侧 ──────────────────────────────────────────

    async def run_ari_loop(self) -> None:
        async for event in self.ari.events():
            if pressed := parse_dtmf(event):
                self._on_dtmf(*pressed)
                continue

            call = parse_stasis_start(event)
            if call is None:
                continue
            try:
                await self._admit(call)
            except AriError:
                log.exception("接管通道失败", channel=call.channel_id)

    def _on_dtmf(self, channel_id: str, digit: str) -> None:
        handler = self._dtmf_handlers.get(channel_id)
        if handler is None:
            log.debug("按键来自未知通道", channel=channel_id, digit=digit)
            return
        log.info("收到按键", channel=channel_id, digit=digit)
        # 交给会话侧异步处理：回复要合成语音，卡在事件循环里会拖住其它事件
        self._dtmf_tasks.append(asyncio.create_task(handler(digit)))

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
