"""单通电话的会话编排：听、想、说，以及随时被打断。

一通电话里同时跑两条流：

- **入向** —— AudioSocket 的音频帧进来，一份喂给 VAD（判断用户是否开口），
  一份喂给 ASR（转成文字）。
- **出向** —— 拿到定稿文本后交给 responder 产生回复，合成成语音播回去。

两条流通过 :meth:`_on_speech_start` 交汇：用户一开口，若我们正在说话，
立刻掐掉。这就是 barge-in，也是整个会话体验的关键。

**为什么用 ASR 的 definite 而不是 VAD 的 SPEECH_END 来断句**：VAD 只看声学，
遇到中文口语里的长停顿容易切断；ASR 的 definite 是模型综合语义判断的，更可靠。
VAD 在这里专职负责打断 —— 那条路径要的是毫秒级响应，ASR 给不了。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

import structlog

from .asr import AsrSession
from .audio import Player, pcm_duration_seconds, silence_pcm, write_wav
from .audiosocket import AudioSocketConnection, FrameType
from .registry import CallContext
from .tts import TtsClient
from .vad import VadEvent, VoiceActivityDetector

log = structlog.get_logger(__name__)

MAX_CALL_SECONDS = 600.0

Responder = Callable[[str], Awaitable[str | None]]
DtmfHandler = Callable[[str], Awaitable[str | None]]


async def echo_responder(text: str) -> str:
    """M3 阶段的占位实现：复述听到的内容，用来验证语音闭环。"""
    return f"我听到你说：{text}"


class CallSession:
    def __init__(
        self,
        conn: AudioSocketConnection,
        context: CallContext,
        *,
        asr: AsrSession,
        tts: TtsClient,
        vad: VoiceActivityDetector,
        responder: Responder = echo_responder,
        greeting: str = "你好，我在。有什么要我做的？",
        answer_delay_seconds: float = 0.0,
        recordings_dir: Path | None = None,
        barge_in_enabled: bool = False,
        after_greeting: Callable[[], Awaitable[None]] | None = None,
        dtmf_handler: DtmfHandler | None = None,
        greeting_is_report: bool = False,
    ) -> None:
        self._dtmf_handler = dtmf_handler
        # 汇报期间不接受指令：音频通道不能被抢走，否则用户听到的就是
        # "汇报中途结束"。从构造时就置位而不是等播放开始，免得读音频的任务
        # 抢先跑起来时窗口还没打开。
        self._report_in_progress = greeting_is_report
        # 但按键**不能丢**。丢了就回到"按 1 批准了，他却说没有要批准的任务"
        # 那个坑里，用户会认为热键又坏了。押后到念完再处理。
        self._deferred_digit: str | None = None
        # 按键在读音频的任务里到达，语音回复在另一个任务里产生。没有锁的话
        # 两边会同时往同一路通话里推音频，听起来就是两个声音叠在一起。
        self._speaking = asyncio.Lock()
        self._barge_in_enabled = barge_in_enabled
        # 回电播报用：开场白（即播报稿）念完之后才算真正播报过，
        # 在这里回调去销账。呼叫没接通或播放失败时不会触发，任务留在队列里重试。
        self._after_greeting = after_greeting
        self.conn = conn
        self.context = context
        self.player = Player(conn)
        self._asr = asr
        self._tts = tts
        self._vad = vad
        self._responder = responder
        self._greeting = greeting
        self._answer_delay_seconds = answer_delay_seconds
        self._recordings_dir = recordings_dir

        self._captured = bytearray()
        self._last_activity = time.monotonic()
        self._call_started = time.monotonic()
        # 用户最近一次停止说话的时刻。定稿延迟要从这里量起 ——
        # 没有它就说不清等待到底花在 ASR 端点检测还是别的地方。
        self._speech_ended_at: float | None = None
        self._speech_started_at: float | None = None
        self._first_partial_at: float | None = None
        self._definite_count = 0
        self._partial_count = 0
        self._dtmf_tasks: list[asyncio.Task] = []
        self._log = log.bind(
            uuid=context.call_uuid,
            caller=context.caller_number,
            direction=context.direction,
        )

    async def run(self) -> None:
        started = time.monotonic()
        self._log.info("通话开始")
        reader: asyncio.Task | None = None
        consumer: asyncio.Task | None = None
        try:
            # 读音频必须**第一件事**就开始，不能等预热和问候语说完。
            # 两个原因，任一都是致命的：
            #   1. ASR 连接建立后若长时间收不到音频包，服务端会判定会话超时
            #      并断开（错误码 45000081）。预热 5 秒加问候语 3 秒足以触发。
            #   2. 用户可能在问候语还没说完时就开口，那时就该能听见并打断。
            reader = asyncio.create_task(self._read_inbound(), name="call-reader")
            consumer = asyncio.create_task(self._consume_transcripts(), name="call-brain")

            await self._warm_up()
            if self._greeting:
                try:
                    await self.say(self._greeting)
                finally:
                    self._report_in_progress = False
                if self._after_greeting:
                    try:
                        await self._after_greeting()
                    except Exception:
                        self._log.exception("开场白回调失败")
                await self._flush_deferred_digit()
            else:
                self._report_in_progress = False

            # 通话的生命周期由**对端挂断**决定，而不是 ASR 结果流的结束。
            # 反过来等 consumer 会有个隐蔽后果：ASR 连接一旦早断，结果流随之
            # 结束，我们就会把还在读音频的 reader 掐掉 —— 电话还通着，音频却
            # 没人处理了。
            await reader

            # 挂断后 _read_inbound 已经调过 asr.finish()，最后的定稿结果马上就到。
            # 给一个上限，免得 ASR 卡住时把整通电话吊在这里。
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(consumer, timeout=10.0)
        except Exception:
            self._log.exception("会话异常")
        finally:
            for task in (*self._dtmf_tasks, consumer, reader):
                if task and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            self._save_recording()
            self._log.info("通话结束", seconds=round(time.monotonic() - started, 1))

    # ── 出向 ────────────────────────────────────────────

    async def say(self, text: str) -> None:
        """合成并播放一段话，边合成边播，全程可被打断。"""
        if not text.strip():
            # 静默返回会让「它没念」和「它念了但没传出去」在日志上一模一样。
            # 稿子被上游清洗成空串时，这是唯一的线索。
            self._log.warning("没有内容可念", t=self._t)
            return
        started = time.monotonic()
        first_byte: float | None = None

        async def timed():
            nonlocal first_byte
            async for chunk in self._tts.synthesize(text):
                if first_byte is None:
                    first_byte = time.monotonic() - started
                    self._log.info("TTS 首包", t=self._t, 用时=round(first_byte, 2))
                yield chunk

        async with self._speaking:
            try:
                await self.player.play_stream(timed())
            except (ConnectionResetError, BrokenPipeError):
                # 用户挂断时 Asterisk 关掉 AudioSocket，正在 drain 的那一帧就炸。
                # 这是正常结束，记成 error 会让日志看起来「老是出故障」，真正的
                # 故障反而淹在里面 —— 实测 62 通电话里 7 次全是这个。
                self._log.info("对端已挂断，停止播报", t=self._t)
            except Exception:
                self._log.exception("合成或播放失败")

    async def _warm_up(self) -> None:
        """开口前先推一段静音预热 RTP 通路，避免开头的字被吃掉。"""
        if self._answer_delay_seconds <= 0:
            return
        await self.player.play(silence_pcm(self._answer_delay_seconds))

    # ── 入向 ────────────────────────────────────────────

    async def _read_inbound(self) -> None:
        """把入向音频同时分给 VAD 和 ASR，并在用户开口时打断播放。"""
        try:
            async for frame in self.conn.frames():
                if frame.type == FrameType.AUDIO:
                    self._captured.extend(frame.payload)
                    self._handle_vad(frame.payload)
                    await self._asr.feed(frame.payload)
                elif frame.type == FrameType.DTMF:
                    # 实测走不到这里：app_audiosocket 只转发音频帧。保留是因为
                    # 协议本身定义了这个帧类型，将来若换成 ARI 外部媒体就会生效。
                    # 真正的按键入口是网关侧的 ARI 事件，见 on_dtmf()。
                    digit = frame.payload.decode("ascii", "replace").strip()
                    self._log.info("AudioSocket 送来按键", t=self._t, digit=digit)
                    self._last_activity = time.monotonic()
                    if digit:
                        self._dtmf_tasks.append(
                            asyncio.create_task(self.on_dtmf(digit))
                        )
                elif frame.type == FrameType.ERROR:
                    self._log.warning("AudioSocket 报错", code=frame.payload.hex())

                if time.monotonic() - self._last_activity > MAX_CALL_SECONDS:
                    self._log.warning("通话超过时长上限，主动挂断")
                    break
        finally:
            # 音频没了说明对端挂断，让 ASR 吐出最后的定稿结果
            await self._asr.finish()

    @property
    def _t(self) -> float:
        """相对通话开始的秒数，日志里用它对齐各个事件。"""
        return round(time.monotonic() - self._call_started, 2)

    async def on_dtmf(self, digit: str) -> None:
        """处理一个按键并把回复念出来。

        公开方法，因为按键实际是从 ARI 事件流进来的 —— Asterisk 的
        ``AudioSocket()`` 只传音频，不传 DTMF。网关侧收到事件后调这里。
        """
        if self._dtmf_handler is None:
            return
        if self._report_in_progress:
            # 只留最后一次按键：连按多下通常是没听见回应又按了一遍，
            # 排队逐个执行会把同一个决定重复做几次。
            self._deferred_digit = digit
            self._log.info("汇报中，按键押后到念完再处理", t=self._t, digit=digit)
            return
        try:
            reply = await self._dtmf_handler(digit)
        except Exception:
            self._log.exception("按键处理失败", digit=digit)
            reply = "抱歉，这个按键没处理成功。"
        if reply:
            await self.say(reply)

    async def _flush_deferred_digit(self) -> None:
        digit, self._deferred_digit = self._deferred_digit, None
        if digit is not None:
            self._log.info("汇报念完，处理押后的按键", t=self._t, digit=digit)
            await self.on_dtmf(digit)

    def _handle_vad(self, pcm: bytes) -> None:
        for result in self._vad.feed(pcm):
            now = time.monotonic()
            if result.event is VadEvent.SPEECH_START:
                self._last_activity = now
                self._speech_started_at = now
                self._first_partial_at = None
                # 播放期间触发多半是听筒声被麦克风拾回来的回声，两种情况
                # 要能在日志里分开，否则查回声问题无从下手。
                playing = self.player.is_playing
                self._log.info(
                    "检测到说话",
                    t=self._t,
                    p=round(result.probability, 3),
                    正在播放=playing,
                )
                if playing:
                    # 播放期间的"说话"分不清是用户插话还是我们自己的回声被
                    # 麦克风拾了回来。实测全是回声，所以默认不打断 ——
                    # 仍然记一行日志，便于后续评估开启的代价。
                    if self._barge_in_enabled:
                        self._log.info("按 barge-in 打断播放", t=self._t)
                        self.player.interrupt()
                    else:
                        self._log.debug("播放中检测到声音，按回声忽略", t=self._t)
            else:
                self._speech_ended_at = now
                spoke_for = (
                    round(now - self._speech_started_at, 2)
                    if self._speech_started_at
                    else None
                )
                self._log.info("说话结束，等待 ASR 定稿", t=self._t, 时长=spoke_for)

    async def _consume_transcripts(self) -> None:
        """处理识别结果。只有定稿的才当作指令。"""
        try:
            await self._consume()
        finally:
            # 这个循环静默退出过：VAD 一切正常、ASR 无输出也无报错，整通电话
            # 颗粒无收。结果流一旦提前结束，消费者就再也收不到东西了，而当时
            # 没有任何日志能说明这件事发生过。
            self._log.info(
                "识别结果流已结束",
                t=self._t,
                收到定稿=self._definite_count,
                收到中间结果=self._partial_count,
            )

    async def _consume(self) -> None:
        async for transcript in self._asr.results():
            if transcript.is_empty:
                continue
            self._last_activity = time.monotonic()

            if not transcript.definite:
                self._partial_count += 1
                # 首个中间结果说明 ASR 已经在出字了。它和定稿之间的差值
                # 就是端点检测的耗时，是判断"卡在哪"的关键一段。
                if self._first_partial_at is None:
                    self._first_partial_at = time.monotonic()
                    self._log.info("ASR 开始出字", t=self._t, text=transcript.text[:40])
                else:
                    self._log.debug("中间结果", text=transcript.text[:80])
                continue

            self._definite_count += 1
            if self._report_in_progress:
                # 汇报期间说的话不当指令。实测这时候 ASR 收到的基本都是听筒里
                # 漏回来的回声 —— 把自己念的内容当成新指令派出去过。
                self._log.info(
                    "汇报中，这句话不当指令", t=self._t, text=transcript.text[:40]
                )
                continue
            waited = (
                round(time.monotonic() - self._speech_ended_at, 2)
                if self._speech_ended_at
                else None
            )
            self._log.info("听到（定稿）", t=self._t, 说完后等待=waited, text=transcript.text)
            self._speech_ended_at = None

            think_started = time.monotonic()
            try:
                reply = await self._responder(transcript.text)
            except Exception:
                self._log.exception("responder 异常")
                reply = "抱歉，我这边出了点问题。"
            if reply:
                self._log.info("开始合成", t=self._t, 思考耗时=round(time.monotonic() - think_started, 2))
                await self.say(reply)
                self._log.info("播放完毕", t=self._t)

    # ── 收尾 ────────────────────────────────────────────

    def _save_recording(self) -> None:
        if not self._recordings_dir or not self._captured:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = Path(self._recordings_dir) / f"{stamp}-{self.context.call_uuid[:8]}.wav"
        write_wav(path, bytes(self._captured))
        self._log.info(
            "录音已保存",
            path=str(path),
            seconds=round(pcm_duration_seconds(bytes(self._captured)), 1),
        )
