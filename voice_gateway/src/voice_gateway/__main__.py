# SPDX-License-Identifier: AGPL-3.0-only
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
from .audiosocket import (
    AudioSocketConnection,
    AudioSocketTransport,
    ProtocolError,
    start_server,
)
from . import keychain_secrets
from .config import settings
from .i18n import LANG_ZH, t
from .dialog import (
    REPORT_DONE,
    WAITING_KIND,
    DialogRouter,
    decision_announcement,
    finish_report,
    render_announcement,
    resolve_decision,
    waiting_notice,
)
from .notifier import SipNotifier
from .registry import CallContext, CallRegistry
from .session import CallSession
from .taskclient import PendingAnnouncement, TaskClient, TaskServerError
from .tts import TTS_HEALTH, TtsClient, credentials_from_settings as tts_credentials
from .usage import process_ledger
from .vad import VoiceActivityDetector

# REPORT_DONE / finish_report / decision_announcement 现在住在 dialog.py：
# 按 0 重听要按 kind 重拼一次决策播报，而 dialog 不能反向 import 这个模块
# （__main__ 已经 import 了 dialog，会成环）。这里保持它们可从
# `voice_gateway.__main__` 取到，调用方和既有测试都不用改。
__all__ = [
    "REPORT_DONE",
    "Gateway",
    "decision_announcement",
    "finish_report",
    "main",
]

DEFAULT_GREETING = t("greeting", LANG_ZH)

# 补报积压时最多一口气念几条。念太多用户根本记不住，剩下的让他问进度。
MAX_SPOKEN_BACKLOG = 2

# 一次回拨最多顺带念掉几条别的完工结果。上限的理由和 MAX_SPOKEN_BACKLOG 一样：
# 电话里没有回滚条，念三条以上用户只会记住最后一条。
MAX_FOLDED_ANNOUNCEMENTS = 2


log = structlog.get_logger(__name__)

# WAITING_KIND 现在住在 dialog.py：render_announcement 也要用它，两处各写
# 一份就是等着它们哪天对不上。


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


def install_stop_signals(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """收到「请退出」就置 ``stop``，让服务走正常的收尾（关连接、落盘）而不是被硬杀。

    macOS / Linux：SIGINT、SIGTERM，挂在事件循环上（和以前一样）。Windows 的事件循环不支持
    ``add_signal_handler``：退回 ``signal.signal``，认 Ctrl+C（SIGINT）和 Ctrl+Break（SIGBREAK）。
    以前 Windows 上这一步什么都没装，Ctrl+C 靠 KeyboardInterrupt 硬打断，Ctrl+Break 直接杀进程。
    """

    def from_signal_handler(*_args) -> None:
        loop.call_soon_threadsafe(stop.set)

    fallback = False
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            fallback = True
            signal.signal(sig, from_signal_handler)
    if fallback and hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, from_signal_handler)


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
        # 电话网关只挂 SIP 这一条通道。WS 直推和 Bark 归 ws_server 那个进程
        # （见 ws_server.app_dispatcher）—— 两边各跑一个分发器，靠 task-server
        # 的认领接口保证同一条播报只有一个进程通知。owner 是认领时的身份。
        self.announcer = AnnouncementDispatcher(
            self.tasks,
            [SipNotifier(self.tasks, self.ari, extension=settings.sip_user_ext)],
            owner="sip",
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
                    # 电话这条路也记账（2026-09-28），和 WS 网关的账合起来才是
                    # 「今天一共花了多少」。上限只在 App 路径上拦：电话接通就是
                    # 连续送音频的形状，没有「按下才开」可拦的那一刻。
                    usage=process_ledger("sip"),
                ) as asr,
                TtsClient(
                    tts_credentials(settings),
                    voice=settings.volc_tts_voice_type,
                    speed_ratio=settings.volc_tts_speed_ratio,
                    response_timeout=settings.volc_tts_response_timeout,
                    usage=process_ledger("sip"),
                    health=TTS_HEALTH,
                ) as tts,
            ):
                router = DialogRouter(self.tasks, context.caller_number)
                greeting, after_greeting, is_report = await self._opening(
                    context, router
                )
                session = CallSession(
                    AudioSocketTransport(conn),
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

    def _backlog_line(self, router: DialogRouter, item: PendingAnnouncement) -> str:
        """补报里的一条。

        等待类状态不能只念 ``announcement``（那只是摘要）：用户听完这条就得
        按键，而按键含义随决策类型变。挂着的若是 choice，念完摘要却不报选项，
        用户按下的 1 就是一次没听过内容的不可逆选择。这段"该怎么拼"的规则
        住在 ``dialog.render_announcement``——App 回拨念播报稿也是同一份。
        """
        return render_announcement(item, pending=router.pending, sign_off=False)

    async def _foldable_announcements(self, task_id: str) -> list[PendingAnnouncement]:
        """这次回拨可以顺带念掉的其它结果。

        **为什么需要它**：一通电话里用户说的每一句都是一个任务，执行器又是
        串行跑的，所以一口气说三件事就会攒下三条待播报；而播报是"一个任务
        一通电话"，手机于是被连着打三次 —— 实测用户的反应是"刚刚为什么给
        我打了"。接通一次就把已完成的都念了，响一次和响三次的信息量一样。

        **只折叠终态的**：等待类（confirm/plan/choice）要用户按键拍板，而
        按键表同时只能对准一个决策，第二个念出来用户按下的键会落到第一个
        上。决策仍然一个一通电话，处理完一个 `arm()` 会接着报下一个。
        """
        try:
            pending = await self.tasks.pending_announcements()
        except TaskServerError as exc:
            log.warning("拉取待播报队列失败，本次只念这一条", error=str(exc))
            return []
        return [
            item
            for item in pending
            if item.task_id != task_id
            and item.announcement
            and WAITING_KIND.get(item.status) is None
        ]

    async def _inbound_opening(self, router: DialogRouter, waiting: int):
        """呼入的开场白。

        两件事要在这里补上：等你拍板的任务，以及回拨没打通的结果。软电话退到
        后台时打不进去，试满次数后就不再骚扰，改成等用户主动打来时说。

        挂着的决策一律经 ``waiting_notice`` / ``_backlog_line`` 按 kind 念，
        不用固定的 HOTKEY_HELP —— 此刻 ``router.pending`` 已经由 ``arm()``
        填好，而按键表就是照它派生的。呼入这条路径可达的场景不止一种：用户
        主动打进来、回拨中途挂断后重拨、以及回拨三次未接后落进 undelivered()
        的补报。
        """
        undelivered = await self.announcer.undelivered()
        # 自动批准没有到期时间，很容易忘了它开着 —— 每通电话都提醒一次
        auto_note = " 提醒一下，自动批准还开着。" if await self._auto_on() else ""

        if waiting and not undelivered:
            return (
                f"{waiting_notice(router.pending, waiting)}{auto_note}",
                None,
                False,
            )

        if not undelivered:
            return DEFAULT_GREETING + auto_note, None, False

        spoken = [
            self._backlog_line(router, item)
            for item in undelivered[:MAX_SPOKEN_BACKLOG]
        ]
        parts = [f"有 {len(undelivered)} 条结果之前没打通，现在告诉你。", *spoken]
        if len(undelivered) > MAX_SPOKEN_BACKLOG:
            parts.append(f"还有 {len(undelivered) - MAX_SPOKEN_BACKLOG} 条，问我进度就行。")
        if waiting:
            parts.append(waiting_notice(router.pending, waiting, lead="另外有"))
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

        # 队列里其它已完工的结果，这一通里一起念掉，不再各打一次电话。
        foldable = await self._foldable_announcements(task_id)
        folded = foldable[:MAX_FOLDED_ANNOUNCEMENTS]
        left = len(foldable) - len(folded)
        folded_ids = [item.task_id for item in folded]

        async def mark_done() -> None:
            # 念完才销账。没接通或播放失败时不会走到这里，任务留在队列里重试 ——
            # 顺带念的那几条同理，中途挂断它们就还在队列里，不会被吞掉。
            #
            # 逐条容错：销账是一条一次 HTTP 调用，中间那条失败不该连累后面的。
            # 一起抛出去的话，排在后面的那条明明已经念给用户听了，却因为别人
            # 的错误留在队列里，下一通电话会把它原样再念一遍。
            marked = 0
            for tid in (task_id, *folded_ids):
                try:
                    await self.tasks.mark_announced(tid)
                except TaskServerError as exc:
                    log.warning("销账失败，这条会再念一次", task=tid, error=str(exc))
                    continue
                marked += 1
            log.info(
                "播报已销账", task=task_id, marked=marked, folded=len(folded_ids)
            )

        # 超出上限没念的那些不会丢：留在队列里，下一通电话或问进度时再报。
        more = f"还有 {left} 条结果，问我进度就行。" if left else ""
        others = [item.announcement for item in folded]

        def wrap_up(parts: list[str]) -> str:
            return finish_report(" ".join(p for p in parts if p))

        # 三种停顿（confirm/plan/choice）共用这一条路径，播报结构一样，只是
        # 措辞不同 —— 不为它们各开一条平行分支。「该拼哪份决策、拼不上时怎么
        # 退化」这段规则住在 dialog.resolve_decision，App 回拨走 report_accept
        # 时没有 router.pending 可传，同一份规则会自动退化成只用
        # task.announcement 当 prompt 的空壳。
        decision = resolve_decision(task, router.pending)
        if decision is not None:
            # 把 router 对准这条正在播报的决策：回拨接通后用户按键，按键表
            # （hotkeys_for）要看的就是 router.pending.kind。resolve_decision
            # 命中 router.pending 时这是原地赋值，不构成额外的状态变化。
            router.pending = decision
            # 决策放最后念：按键表是听完立刻要用的，后面再接一段完工汇报，
            # 用户听到末尾已经忘了刚才该按几。
            decision_text = render_announcement(task, pending=decision, sign_off=False)
            return wrap_up([*others, more, decision_text]), mark_done, True

        return wrap_up([task.announcement, *others, more]), mark_done, True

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
    install_stop_signals(asyncio.get_running_loop(), stop)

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
    # 火山 / Bark 的密钥：.env 里空着才看登录钥匙串（2026-12-06，见 keychain_secrets）。
    keychain_secrets.apply(settings)
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
