"""单通电话的会话编排：听、想、说，以及随时被打断。

只面对 :class:`~voice_gateway.transport.Transport`，不关心对端是 Asterisk
的 AudioSocket 还是原生 App 的 WebSocket。一通电话里同时跑两条流：

- **入向** —— 传输层的音频事件进来，一份喂给 VAD（判断用户是否开口），
  一份喂给 ASR（转成文字）。按住说话的 App 路径传 ``vad=None``：开口和端点
  都由按钮给出，VAD 没有可判的东西。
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

from .asr import AsrSession, Transcript
from .audio import _Pacer, Player, pcm_duration_seconds, silence_pcm, write_wav
from .registry import CallContext
from .transport import AudioIn, DtmfIn, TalkEnd, TalkStart, Transport
from .tts import TtsClient
from .vad import VadEvent, VoiceActivityDetector

log = structlog.get_logger(__name__)

MAX_CALL_SECONDS = 600.0

# 松手到「ASR 该把这句定稿吐出来了」的预估时长，只用来算下面那个兜底超时。
# 取值要盖过火山 ASR 的 end_window_size（默认 800ms）——保活静音是按实时喂的，
# 端点检测要攒够那么久的静音才判停。ws_server 按实际配置传入更贴合的值。
PTT_ENDPOINT_SILENCE_SECONDS = 1.1

# 松手之后再多等这么久，等保活静音让 ASR 把尾巴那句定稿吐出来。过了还没来，
# 就认为按住期间攒下的定稿已经是全部内容，直接行动。
PTT_FLUSH_GRACE_SECONDS = 0.8

# 「按住说话」空闲期喂给 ASR 的静音片长度。
#
# **为什么必须喂**：火山流式 ASR 建立会话后若一段时间收不到音频包，就判这个
# 会话已经结束（45000081 "waiting next packet timeout, session has ended"）。
# 电话链路从接通起 Asterisk 就持续送 20ms 帧，静音也送，所以从来撞不到；App
# 链路则相反 —— App 只在按住按钮期间发帧，而 `_read_inbound` 又把没按住时收到
# 的音频全丢掉（回声环路那道闸），于是从连上到用户第一次按下，ASR 一个包都
# 收不到。实测几十秒后会话被服务端掐掉，用户再按住说话是在往一个死会话里灌音频，
# 日志上只剩一串 45000081 和「松手后没听到内容」。
#
# 100ms 与 :data:`voice_gateway.asr.UPLINK_CHUNK_MS` 对齐：一片保活静音正好
# 凑成一个上行分片，不会在 AsrSession 里留下半片零头。**按实时节奏一片一片喂**，
# 不能攒成一大块一次灌 —— 那样服务端的音频时间轴会窜到墙钟前面，端点检测跟着
# 一起错位。
PTT_KEEPALIVE_CHUNK_MS = 100

# 一次「按住说话」最多按这么久，超了服务端自己当作松开。
#
# **这是最后一道防线，不是优化**。按下和松开都由客户端说了算（``talk_start`` /
# ``talk_end`` 两帧），所以只要客户端那头的「松开」丢了一次——手势被系统手势
# 抢走而 SwiftUI 不给取消回调、App 被切到后台、进程卡住——服务端就会一直以为
# 用户还按着：``_ptt_active`` 为真，入向音频一路进 ASR，录音一路往 ``_captured``
# 里堆，没有任何东西会让它停下来。客户端那头怎么修都可能再出别的 bug，这道闸
# 必须在服务端自己这儿。
#
# **120 秒**：比客户端那道 90 秒的看门狗长（``PttSafety.maxHoldSeconds``），
# 让正常情况下由客户端先收拾干净、日志里因果清楚；又远短于
# ``MAX_CALL_SECONDS``（600 秒）——不然一次卡住就是十分钟的录音和十分钟的
# ASR 音频时长。真人按住说一句话撑死三四十秒，120 秒不会误伤。
MAX_PTT_SECONDS = 120.0

Responder = Callable[[str], Awaitable[str | None]]
DtmfHandler = Callable[[str], Awaitable[str | None]]
# App 字幕回推用的钩子，SIP 路径不传（AudioSocket 没有文本信道）。
AsrHook = Callable[[Transcript], Awaitable[None]]
SayHook = Callable[[str], Awaitable[None]]


async def echo_responder(text: str) -> str:
    """M3 阶段的占位实现：复述听到的内容，用来验证语音闭环。"""
    return f"我听到你说：{text}"


class CallSession:
    def __init__(
        self,
        transport: Transport,
        context: CallContext,
        *,
        asr: AsrSession,
        tts: TtsClient,
        vad: VoiceActivityDetector | None,
        responder: Responder = echo_responder,
        greeting: str = "你好，我在。有什么要我做的？",
        answer_delay_seconds: float = 0.0,
        recordings_dir: Path | None = None,
        barge_in_enabled: bool = False,
        after_greeting: Callable[[], Awaitable[None]] | None = None,
        dtmf_handler: DtmfHandler | None = None,
        greeting_is_report: bool = False,
        on_asr: AsrHook | None = None,
        on_say_start: SayHook | None = None,
        on_say_end: Callable[[], Awaitable[None]] | None = None,
        ptt_endpoint_seconds: float = PTT_ENDPOINT_SILENCE_SECONDS,
        max_ptt_seconds: float = MAX_PTT_SECONDS,
    ) -> None:
        self._dtmf_handler = dtmf_handler
        # App 路径的回推钩子。SIP 路径全为 None，下面每处调用都先判空。
        self._on_asr = on_asr
        self._on_say_start = on_say_start
        self._on_say_end = on_say_end
        self._ptt_endpoint_seconds = ptt_endpoint_seconds
        # 「按住说话」是否正按着。松手补静音、以及日志里区分 PTT 发言和
        # 电话那种连续音频，都看它。
        self._ptt_active = False
        # 这一次是什么时候按下的。只用来判那道超时闸，见 MAX_PTT_SECONDS。
        self._ptt_started_at: float | None = None
        self._max_ptt_seconds = max_ptt_seconds
        # 没有 VAD 就是「按住说话」模式（App 路径）：按钮是唯一的话筒开关，也是
        # 唯一的端点。两条规则都从这里派生：
        #   1. 没按着按钮时到达的音频一律丢弃。Mac / 手机上没有 AEC，扬声器里
        #      的回复会被麦克风录回去。实测第一版就把自己念的「收到，我这就去办」
        #      当成新指令派出去了两单，一句回复引出一句回复，自言自语。
        #   2. 按住期间 ASR 自己吐的定稿先攒着，松手后才一起行动。否则中途
        #      停顿 800ms 就被 ASR 当成说完了，半句话派出去，后半句被丢。
        # 电话路径（有 VAD）维持原逻辑：定稿即行动。
        self._ptt_mode = vad is None
        self._ptt_pending: list[str] = []
        self._ptt_flush: asyncio.Task | None = None
        self._ptt_dropped = 0
        # 空闲期往 ASR 喂静音的保活任务，只在按住说话模式下起。见
        # PTT_KEEPALIVE_CHUNK_MS。
        self._keepalive: asyncio.Task | None = None
        # 保活任务和读音频任务是两个写者，都往同一条 ASR 上行流里灌。
        # AsrSession.feed 内部有 await（攒片、补时间轴、发送），两边交错进去
        # 会把分片序号写乱，服务端看到的是一条乱序的流。一把锁按住即可。
        self._asr_feeding = asyncio.Lock()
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
        self.transport = transport
        self.context = context
        self.player = Player(transport)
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
            if self._ptt_mode:
                # 电话路径不需要：Asterisk 从接通起就一直送帧，静音也送。
                self._keepalive = asyncio.create_task(
                    self._keep_asr_alive(), name="asr-keepalive"
                )

            await self._warm_up()
            if self._greeting:
                await self._speak_opening(self._greeting, self._after_greeting)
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
            for task in (
                *self._dtmf_tasks,
                self._ptt_flush,
                self._keepalive,
                consumer,
                reader,
            ):
                if task and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            self._save_recording()
            self._log.info("通话结束", seconds=round(time.monotonic() - started, 1))

    # ── 出向 ────────────────────────────────────────────

    async def _speak_opening(self, text: str, after) -> None:
        """念一段话，念完了才做善后。

        「善后」对回电播报来说就是销账：呼叫没接通、播放中途失败都走不到这里，
        任务留在队列里等下一次。三步的顺序是有讲究的：

        1. 念（期间 ``_report_in_progress`` 挡着指令，音频通道不能被抢走，
           否则用户听到的就是"汇报中途结束"）；
        2. 无论念成没念成都把窗口关掉 —— 留着的话这通电话后面全程不收指令；
        3. 押后的那个按键补处理。丢了就回到"按 1 批准了，它却说没有要批准的
           任务"那个坑里。
        """
        try:
            await self.say(text)
        finally:
            self._report_in_progress = False
        if after is not None:
            try:
                await after()
            except Exception:
                self._log.exception("开场白回调失败")
        await self._flush_deferred_digit()

    async def report(self, text: str, after=None) -> None:
        """会话中途插播一段播报稿（M6 的 WS 回拨）。

        和电话回拨「把播报稿当开场白念」是**同一套语义**，只是入口不同：那边
        是接通即念，这边是 App 接听之后在一条已经跑着的会话里念。共用
        :meth:`_speak_opening` 而不是各写一份，是因为那三步的顺序（封锁指令 →
        念完才销账 → 补按键）每一条都是踩出来的，两份必然会漂。

        念完还能接着追问：会话没有结束，麦克风还在，这正是「回拨不是单向
        通知」那句话在 App 链路上的落地。
        """
        self._report_in_progress = True
        await self._speak_opening(text, after)

    async def say(self, text: str) -> None:
        """合成并播放一段话，边合成边播，全程可被打断。

        **念完必打一行账**（M7）：真机上反复出现「文字出来了、声音没有」，
        而「TTS 一个字节都没合成」和「合成了但没传到手机上」在日志里长得一模
        一样。现在每念一句都记：合成了多少字节、真的往下推了多少帧、结果是
        念完还是被打断。App 那头有一份对称的账（`PlaybackTally`），两个数一对
        病因当场就分得出来 —— 服务端 0 字节就是 TTS 的事，服务端有帧而 App
        收到 0 字节就是连接/播放引擎的事。
        """
        if not text.strip():
            # 静默返回会让「它没念」和「它念了但没传出去」在日志上一模一样。
            # 稿子被上游清洗成空串时，这是唯一的线索。
            self._log.warning("没有内容可念", t=self._t)
            return
        started = time.monotonic()
        first_byte: float | None = None
        synthesized = 0

        async def timed():
            nonlocal first_byte, synthesized
            async for chunk in self._tts.synthesize(text):
                if first_byte is None:
                    first_byte = time.monotonic() - started
                    self._log.info("TTS 首包", t=self._t, 用时=round(first_byte, 2))
                synthesized += len(chunk)
                yield chunk

        async with self._speaking:
            await self._notify_say_start(text)
            result = None
            try:
                result = await self.player.play_stream(timed())
            except (ConnectionResetError, BrokenPipeError):
                # 用户挂断时 Asterisk 关掉 AudioSocket，正在 drain 的那一帧就炸。
                # 这是正常结束，记成 error 会让日志看起来「老是出故障」，真正的
                # 故障反而淹在里面 —— 实测 62 通电话里 7 次全是这个。
                self._log.info("对端已挂断，停止播报", t=self._t)
            except Exception:
                self._log.exception("合成或播放失败")
            finally:
                self._log_say_tally(text, synthesized, first_byte, result, started)
                await self._notify_say_end()

    def _log_say_tally(self, text, synthesized, first_byte, result, started) -> None:
        """一句念完的账。**N=0 那一行必须是 warning**——它是「服务端压根没出声」
        的铁证，混在一堆 info 里就等于没有。"""
        frames = getattr(self.player, "frames_sent", 0)
        fields = {
            "t": self._t,
            "字数": len(text),
            "合成字节": synthesized,
            "发出帧": frames,
            "首包秒": round(first_byte, 2) if first_byte is not None else None,
            "结果": result.name if result is not None else "异常",
            "用时": round(time.monotonic() - started, 2),
        }
        if synthesized == 0:
            self._log.warning("念完了但一个字节都没合成出来——TTS 这条路是断的", **fields)
        elif frames == 0:
            self._log.warning("合成了却一帧都没推下去——传输这条路是断的", **fields)
        else:
            self._log.info("这句念完", **fields)

    async def _notify_say_start(self, text: str) -> None:
        """告诉 App「开始念这段」——字幕气泡随 TTS 音频一起出现。钩子炸了不能拖累通话。"""
        if self._on_say_start is None:
            return
        try:
            await self._on_say_start(text)
        except Exception:
            self._log.exception("on_say_start 钩子失败")

    async def _notify_say_end(self) -> None:
        if self._on_say_end is None:
            return
        try:
            await self._on_say_end()
        except Exception:
            self._log.exception("on_say_end 钩子失败")

    async def _notify_asr(self, transcript: Transcript) -> None:
        """把识别结果（中间态和定稿都算）回推给 App 做实时字幕。

        汇报期间也照推——字幕只是显示，和「这句话算不算指令」是两回事。
        """
        if self._on_asr is None:
            return
        try:
            await self._on_asr(transcript)
        except Exception:
            self._log.exception("on_asr 钩子失败")

    async def _warm_up(self) -> None:
        """开口前先推一段静音预热 RTP 通路，避免开头的字被吃掉。"""
        if self._answer_delay_seconds <= 0:
            return
        await self.player.play(silence_pcm(self._answer_delay_seconds))

    # ── 入向 ────────────────────────────────────────────

    async def _read_inbound(self) -> None:
        """把入向音频同时分给 VAD 和 ASR，并在用户开口时打断播放。"""
        try:
            async for event in self.transport.events():
                if isinstance(event, AudioIn):
                    if self._ptt_mode and not self._ptt_active:
                        # 见 __init__ 里 _ptt_mode 的说明：这是回声环路的入口。
                        self._ptt_dropped += 1
                        if self._ptt_dropped == 1:
                            self._log.info("未按住时收到音频，丢弃", t=self._t)
                        continue
                    self._captured.extend(event.pcm)
                    self._handle_vad(event.pcm)
                    await self._feed_asr(event.pcm)
                elif isinstance(event, DtmfIn):
                    # SIP 路径实际走不到这里（AudioSocket 不传 DTMF，按键从
                    # ARI 事件直接调 on_dtmf()）；WS 路径的热键按钮从这里进。
                    self._log.info("传输层送来按键", t=self._t, digit=event.digit)
                    self._last_activity = time.monotonic()
                    self._dtmf_tasks.append(
                        asyncio.create_task(self.on_dtmf(event.digit))
                    )
                elif isinstance(event, TalkStart):
                    # 按钮按下即打断，不看 barge_in_enabled —— 那个开关是为了
                    # 压住 VAD 的回声误判，而按钮是物理事件，没有误判。
                    self._ptt_active = True
                    self._ptt_started_at = time.monotonic()
                    self._last_activity = time.monotonic()
                    if self._ptt_dropped:
                        self._log.info("未按住期间丢弃的音频帧", t=self._t, frames=self._ptt_dropped)
                        self._ptt_dropped = 0
                    # 松手后的等待期内又按下：当作同一句话的续，攒着的不动。
                    self._cancel_ptt_flush()
                    self._log.info(
                        "按住说话", t=self._t, 正在播放=self.player.is_playing
                    )
                    self.player.interrupt()
                elif isinstance(event, TalkEnd):
                    # 松手就是端点。这里**不再**一次性补一大块静音去逼定稿 ——
                    # 保活任务本来就在按实时节奏喂静音，松手后它自然接着喂，
                    # ASR 的端点检测攒够 end_window 就会吐定稿。
                    #
                    # 去掉那一大块的两个理由：一是同一条上行流上少一个写者，
                    # 这次的 45000081 就是"ASR 上行谁在喂"没想清楚惹的；二是
                    # 一次灌 1.1 秒会让服务端的音频时间轴窜到墙钟前面，而
                    # AsrSession._catch_up 存在的意义正是把这两者对齐。代价是
                    # 定稿晚 end_window（800ms）到 —— 和电话路径本来就一样。
                    #
                    # 没按过 talk_start 的孤立 talk_end 仍然忽略。
                    if self._ptt_active:
                        self._log.info("松开说话，等保活静音触发定稿", t=self._t)
                        self._end_ptt()
                    else:
                        self._log.debug("孤立的 talk_end，忽略", t=self._t)

                if time.monotonic() - self._last_activity > MAX_CALL_SECONDS:
                    self._log.warning("通话超过时长上限，主动挂断")
                    break
        finally:
            # 收工前先停保活：finish() 会把压着的那片当结束包发出去，此时
            # 还有人在往里喂静音的话，结束包后面又冒出音频包，服务端直接报错。
            await self._stop_keepalive()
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
        if self._vad is None:
            # push-to-talk 路径（WS）：开口与端点都由按钮给出，VAD 无事可做。
            # 白跑一遍 silero 只换来一串"检测到说话"日志和每帧的推理开销。
            return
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
            await self._notify_asr(transcript)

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

            if self._ptt_mode:
                if self._ptt_active:
                    self._ptt_pending.append(transcript.text)
                    self._log.info("按住中，定稿先攒着等松手", t=self._t)
                    continue
                # 松手后的尾巴到了，不用再等超时。
                self._cancel_ptt_flush()
                await self._act_on(self._take_ptt_pending(transcript.text))
            else:
                await self._act_on(transcript.text)

    async def _act_on(self, text: str) -> None:
        """把一句完整的话交给 responder，并念出回复。"""
        think_started = time.monotonic()
        try:
            reply = await self._responder(text)
        except Exception:
            self._log.exception("responder 异常")
            reply = "抱歉，我这边出了点问题。"
        if reply:
            self._log.info("开始合成", t=self._t, 思考耗时=round(time.monotonic() - think_started, 2))
            await self.say(reply)
            self._log.info("播放完毕", t=self._t)

    # ── 按住说话 ────────────────────────────────────────

    async def _feed_asr(self, pcm: bytes) -> None:
        """往 ASR 送一段音频。所有写者都走这里，序号才不会被写乱。"""
        async with self._asr_feeding:
            await self._asr.feed(pcm)

    async def _keep_asr_alive(self) -> None:
        """空闲期按实时节奏往 ASR 喂静音，别让服务端把会话判超时。

        为什么需要，见 :data:`PTT_KEEPALIVE_CHUNK_MS`。三条规矩：

        - **按住期间不喂**：那会儿真实音频接管，两股音频叠在一起就是噪声。
        - **不进录音**：``_captured`` 只存用户真说过的话，掺进保活静音会让
          回放出来的录音里每句话之间都拉出长长的空白，对不上时间轴。
        - **节拍器用绝对时刻推进**（``_Pacer``）：按住期间跳过的那几拍照样在
          走，松手后接着喂不会突然多补一段，服务端的时间轴始终贴着墙钟。
        """
        chunk = silence_pcm(PTT_KEEPALIVE_CHUNK_MS / 1000)
        pacer = _Pacer(interval=PTT_KEEPALIVE_CHUNK_MS / 1000)
        pacer.start()
        fed = 0
        try:
            while True:
                await pacer.wait()
                # 100ms 一拍，而且**不靠客户端送任何东西就会自己响**——全场
                # 只有这一个这样的节拍器，所以那道「按住超时」的闸挂在这里
                # 最稳：客户端彻底哑掉（连音频都不发了）时它照样到点。
                self._release_ptt_if_overdue()
                if self._ptt_active:
                    continue
                await self._feed_asr(chunk)
                fed += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            # 保活挂了不该拖垮通话，但必须留下痕迹 —— 否则表现又是
            # "过一会儿就聋了"，和这次一模一样。
            self._log.exception("ASR 保活任务异常", t=self._t, 已喂片数=fed)

    async def _stop_keepalive(self) -> None:
        task, self._keepalive = self._keepalive, None
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def _take_ptt_pending(self, tail: str = "") -> str:
        parts = [*self._ptt_pending, tail]
        self._ptt_pending = []
        return "".join(part.strip() for part in parts if part.strip())

    def _end_ptt(self) -> None:
        """松手：按钮就是端点，攒着的定稿等尾巴到齐就行动。

        两条路共用它——客户端送来的 ``talk_end``，以及那道超时闸替它松的手
        （:meth:`_release_ptt_if_overdue`）。**必须是同一份实现**：超时那条路
        走的如果是「丢掉这一段」而不是「当作松开」，用户按住说了半天、客户端
        那一帧丢了，说过的话就白说了。日志那一行由调用方各打各的，两条路
        在日志上要分得开。
        """
        self._ptt_active = False
        self._ptt_started_at = None
        self._last_activity = time.monotonic()
        if self._ptt_mode:
            self._ptt_flush = asyncio.create_task(
                self._flush_ptt_after(
                    self._ptt_endpoint_seconds + PTT_FLUSH_GRACE_SECONDS
                ),
                name="ptt-flush",
            )

    def _release_ptt_if_overdue(self) -> None:
        """按太久了就替他松开。理由见 :data:`MAX_PTT_SECONDS`。

        **这一行日志必须是 warning**：走到这里说明客户端的 ``talk_end`` 丢了
        一次，是个真 bug 的痕迹。混在一堆 info 里的话，下次又是「只知道录了
        很久，不知道为什么」。
        """
        if not self._ptt_active or self._ptt_started_at is None:
            return
        held = time.monotonic() - self._ptt_started_at
        if held < self._max_ptt_seconds:
            return
        self._log.warning(
            "按住说话超过上限，当作松开——客户端那一帧 talk_end 没来",
            t=self._t,
            按住秒数=round(held, 1),
            上限秒数=self._max_ptt_seconds,
        )
        self._end_ptt()

    def _cancel_ptt_flush(self) -> None:
        if self._ptt_flush is not None and not self._ptt_flush.done():
            self._ptt_flush.cancel()
        self._ptt_flush = None

    async def _flush_ptt_after(self, delay: float) -> None:
        """松手后等尾巴定稿的兜底：等不到就用攒下的内容行动。"""
        await asyncio.sleep(delay)
        # 先摘掉引用再行动：行动期间再来的定稿不会 cancel 到正在念的回复。
        self._ptt_flush = None
        text = self._take_ptt_pending()
        if text:
            self._log.info("松手后没等到尾巴定稿，用攒下的内容行动", t=self._t, text=text)
            await self._act_on(text)
        else:
            self._log.info("松手后没听到内容", t=self._t)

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
