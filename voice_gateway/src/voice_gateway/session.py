# SPDX-License-Identifier: AGPL-3.0-only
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
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import structlog

from .asr import AsrSession, Transcript
from .client_speech import (
    KIND_BY_PRIORITY,
    PROVIDER_LABELS,
    ClientSpeechPlayer,
    ClientTtsFailed,
    looks_truncated,
)
from .echo_guard import RecentSpeech
from .latency import SPEECH_SOURCE_GATEWAY, LatencyBook, SpeechLatencyBook
from .audio import _Pacer, PlaybackResult, Player, pcm_duration_seconds, silence_pcm, write_wav
from .constants import FRAME_MS, SAMPLE_RATE, SAMPLE_WIDTH
from .gate import (
    AGENT_RUNNING,
    AGENT_WAITING,
    CLOSE_HANGOVER,
    GateAction,
    SpeechGate,
    voice_gate_open,
)
from .heard import has_words
from .registry import CallContext
from .speech_floor import SpeechFloor, SpeechPriority, Turn
from .transport import (
    AsrMode,
    AudioIn,
    CallEnd,
    CallStart,
    ClientTranscript,
    DtmfIn,
    Mute,
    SayAck,
    TalkEnd,
    TalkInterrupt,
    TalkStart,
    Transport,
    TtsMode,
    UtteranceStart,
)
from .i18n import LANG_ZH, localize, t
from .logredact import said
from .taskclient import interrupt_failure_message
from .tts import TtsClient, TtsError, TtsFatalError
from .tts_cache import TtsBudgetExceeded, is_fixed
from .uplink import (
    DIGITAL_SILENCE_PEAK,
    NO_AUDIO_MESSAGE,
    CallUplinkStats,
    UtteranceTally,
    pcm_peak,
)
from .vad import VadEvent, VoiceActivityDetector

# 持续通话开始后多久做一次「上行体检」：到点把收到多少帧、峰值多少、VAD 最高
# 几分打一行。一帧都没有 / 全是数字静音的话再给 App 送一句人话。
CALL_UPLINK_CHECK_SECONDS = 5.0
# 通话里收到的全是数字静音时给 App 的那句话。原因多半是系统电话刚切换、
# 手机麦克风还没接回来（App 会自己重起采集），不是「被别的程序占着」。
CALL_UPLINK_SILENT_NOTICE = t("uplink_silent", LANG_ZH)

# ── 持续通话吞字（2026-10-03）的诊断与修法 ─────────────────────
# 上行连着这么多帧全 0 才在日志里记一段「全 0」（100ms）：零星一两帧不刷屏。
ZERO_RUN_LOG_FRAMES = 5
# 采集「真的断了」：连着这么久全 0（和 App 那头「兜底采集断流」的 1.5 秒同一个口径），
# 真声音回来的那一刻 VAD 从干净状态开始认。**一句话进行中不重置**——说话中途夹的
# 那一小段全 0 对门来说就是静音（照常数停顿），VAD 接着上一刻往下认。
CAPTURE_GAP_RESET_FRAMES = 75
# 「等尾巴时又开口」续上的那句：前面已经送过 ASR 的音频整段补进新开的请求，由新请求
# 出一份完整的字（真机 16:17「在 test 四文件里加一行，叫你好」被劈成三条请求，第一条认
# 成「泰式按摩」，最后一条的结果没回来）。再长就退回老办法（各条请求的字拼起来）——
# 补进去的音频要再花一遍钱。
CARRY_MAX_SECONDS = 30.0

log = structlog.get_logger(__name__)

MAX_CALL_SECONDS = 600.0

# ── 手机本机识别（2026-10-20）──────────────────────────────
# 手机自己做识别时（``asr_mode client``），一句话的定稿随 ``transcript {final: true}``
# 上来。松手 / 门关之后最多等它这么久（手机要先把识别器收尾到说完那一刻，真机一般
# 几百毫秒）；到点还没来就用已经到的字行动、或者当没听到。
CLIENT_FINAL_WAIT_SECONDS = 5.0

# 松手到「ASR 该把这句定稿吐出来了」的预估时长，只用来算下面那个兜底超时。
#
# 改成「松手即发结束包」之后（见 :meth:`AsrSession.end_utterance`），服务端
# 收到负序列号那一包就把最后一句吐回来，不用再等 end_window 那 800ms 静音。
# 这个值于是从「必须等够的时间」退化成「兜底超时的一个加数」——留着是因为
# 结束包也可能石沉大海（连接刚好断了），那时还得有人把攒下的话派出去。
PTT_ENDPOINT_SILENCE_SECONDS = 1.1

# 松手之后再多等这么久，等 ASR 把尾巴那句定稿吐出来。过了还没来，
# 就认为按住期间攒下的定稿已经是全部内容，直接行动。
PTT_FLUSH_GRACE_SECONDS = 0.8
# 松手后那道兜底到点时请求还在收尾，最多再等多久（2026-10-03 第二轮）：盖过「开一条请求
# 的超时（10 秒）+ 等定稿的上限（asr.FINAL_RESULT_MAX_WAIT）」。2026-10-05 再加一轮：
# 音频没送到火山时整段重送一次（再等一次定稿），20 → 30。
PTT_FLUSH_MAX_EXTRA_SECONDS = 30.0

# 记着最近多少条识别请求是怎么开的（门开的 / 按钮开的、哪一通电话，见
# ``Session._request_heard``）。迟到的定稿最多晚几十秒，一条连接上这么多句足够盖住。
REQUEST_HEARD_MAX = 64

# 「按住说话」模式下那个节拍器的周期。
#
# **它以前是干什么的**：以前这里每 100ms 往 ASR 喂一片 100ms 的静音，为的是
# 别让火山把久不收包的会话判结束（45000081）。那个保活按 1:1 烧 ASR 音频时长
# ——App 只要连着，一个字不说也在烧钱。2026-09-17 把用户的终身配额烧光了：
# 日志里「服务端已消化秒」最大 45236 秒（12.6 小时），而真实说话只有百来秒。
#
# **现在它不喂任何东西**。ASR 请求改成跟着一次按住说话走（按下才开、松手就
# 收），空闲时根本没有会话，也就没有什么需要保活 —— 45000081 从根上不存在了。
# 留着这个节拍器只为一件事：那道「按住超时」的闸得挂在一个**不靠客户端送任何
# 东西就会自己响**的东西上，见 :data:`MAX_PTT_SECONDS`。
PTT_TICK_MS = 100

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

# 持续通话里「现在谁在说」的三档，App 状态栏照着显示（2026-09-28）。
PHASE_LISTENING = "listening"  # 在听你说
PHASE_THINKING = "thinking"    # 在想（你说完了，等识别定稿 / 等 agent 回话）
PHASE_SPEAKING = "speaking"    # agent 在说
# agent 在干活，语音门关着（2026-09-28）。App 状态栏写「agent 在干活 · 语音已关」，
# 右边按钮变成橙色「按住打断」。
PHASE_WORKING = "working"
# 任务停下来等你决定，语音门同样关着（2026-09-28 晚）：只认拨号键 1 / 2 / 5 和
# 屏幕按钮。App 状态栏写「等你批准 · 按 1 批准 2 拒绝」。老 App 不认这一档，
# 会当成「在听你说」。
PHASE_WAITING = "waiting"
# 正在接通（2026-09-30）：通话刚建起来，问候语还没念完、或者手机的麦克风还没送来
# 真声音（iPhone 上系统电话一切换，兜底采集先送一两秒全 0，App 重起采集之后才有
# 声音）。门关着，状态栏写「正在接通…」，不再先闪一下「在听你说」。老 App 不认
# 这一档，会当成「在听你说」——和以前一样。
PHASE_CONNECTING = "connecting"

# 连着收到这么多帧**不是数字静音**的音频，才算手机的麦克风真接上了（100ms）。
UPLINK_READY_FRAMES = 5
# 「接通中」最多挂这么久：手机的麦克风一直只送全 0（或者一帧都不送），也不能让
# 状态栏永远停在「正在接通…」。到点放开、打一行 warning——那种情况上行体检
# （CALL_UPLINK_CHECK_SECONDS）已经给 App 发过横幅了。
CONNECTING_MAX_SECONDS = 10.0

# ── 过时的播报要撤回（2026-09-29）──────────────────────────
#
# 一句正在念（或者排着队要念）的话，它说的那件事已经过去了，就不该再念下去。
# 真机：「要你批准」念到一半用户在屏幕上点了批准，那句还是念完了；念完之后
# 门按「那一刻」的状态重算，落到「在听你说」，几秒后才冒出下一条汇报。
#
# 现在至少覆盖「等你决定」这一类（needs_confirm / needs_plan / needs_choice）：
# 那条请求一旦被决定掉（屏幕按钮、拨号键 1/2、按 5 开自动、别的设备、按住打断），
# 这句立刻停、App 那边缓冲的也清掉（``say_abort`` 帧），紧跟一句决定确认。

DECISION_STATUSES = frozenset({"needs_confirm", "needs_plan", "needs_choice"})

# 撤回时先温和地停（正在推帧的话 20ms 内见效）；等这么久还没停，说明卡在等
# TTS 首包上，直接取消那次合成。
RETRACT_GRACE_SECONDS = 0.06

# 刚撤回过的任务，这么多秒内本连接自己的那次决定不再单独念一遍确认。
RECENT_RETRACTION_SECONDS = 10.0

# 「马上要念一条汇报」的保持期：任务做完了（task 事件到了）、汇报还没被分发器
# **认领**（:meth:`CallSession.claim_report`），这段时间状态栏写「在想」、门关着，
# 不闪「在听你说」。分发器被事件叫醒后几十毫秒内就会认领；万一没来（别的进程念
# 了、稿子是空的），到点放开。
#
# **这个计时只管「还没认领」那一段**（2026-09-29）。一旦认领、开始合成，门就跟着
# 这条汇报走：合成中、念着、App 还在播、念完再加回声保护期——TTS 首包慢多少秒都
# 一样关着，和这 5 秒无关。放开也只是「不再因为等汇报而关」，别的理由（在念、在
# 干活）照样关着：它**不能把门打开**，只能把门交还给别的条件。
EXPECT_REPORT_SECONDS = 5.0

# 疑似回声被丢掉时给 App 的一句话（横幅）。多半用户根本没说话，这句只是让「万一
# 真是我说的」有个交代。
ECHO_DROPPED_NOTICE = t("echo_dropped", LANG_ZH)

# CallSession.report 的返回值之一：汇报念到一半挂断了（2026-09-30 问题 2）。没销账，
# 也不是合成失败——ws_server 据此抛 ReportCutByHangup，分发器留着它等下一通电话。
REPORT_CUT = "cut"
# 另一个返回值（2026-10-06 B3）：念着的汇报给一条刚到的「要你批准」让了位
# （:meth:`CallSession.yield_for_request`）。没销账，ws_server 据此抛 ReportYielded，
# 分发器先念请求、再把这条汇报从头念一遍。
REPORT_YIELDED = "yielded"


# 念完汇报、销账之前，等手机证明它还连着的上限（2026-12-29）。连着的话一个来回就回了；等不到就当
# 没念到：多响一次好过丢一条。
PEER_ALIVE_TIMEOUT = 15.0


class Urgent(str):
    """按键回话里的「决策确认」（2026-10-06 B3）。

    ``dtmf_handler`` 回这个（而不是普通 ``str``）= 这句是用户刚做的决定的即时反馈：
    最高档（:attr:`SpeechPriority.CONFIRM`），排队插到最前面，正在念的汇报 / 请求 /
    进度 / 重听让位。普通 ``str`` 照旧是一般回话（:attr:`SpeechPriority.REPLY`）。
    """

# 汇报念着的时候也当场处理的按键（2026-09-30；1/2 补在 2026-10-12，待办表 D1）。
# 5 是自动批准开关：App 会话页上它是个切换按钮，按下去就要看到服务端切没切——
# 押到一段二十几秒的汇报念完才切，按钮只能干等、或者先弹回去再跳过来。1/2
# 是批准/否决：这是用户刚做的决定，agent 在后台等这个键往下走，不该被一段跟这个
# 决定无关的汇报拖住——真等汇报念完才批，等于逼用户把整句听完才算数。三个键
# 本身都当场处理。回话：有等决定的请求挂着时，`dtmf_handler` 回的是决策确认
# （:class:`Urgent`，2026-10-06 B3）——打断这段汇报先念，汇报排回去从头再念、
# 不丢；没有等决定的请求时，回的是普通 str（比如「现在没有要你批准的」），照旧
# 排在汇报后面念，不打断。SIP 那条老路（已停用）走的是同一份 ``on_dtmf``，没有
# 另一套押后逻辑，这条改动对它一样生效。
IMMEDIATE_DIGITS = frozenset({"1", "2", "5"})

# 按 3 听进度 / 按 0 重听（2026-10-01 第九轮）。这两个键的回话不是按下那一刻就拼好
# 的快照，而是**轮到它念的那一刻**（拿到播放锁之后）才现查现拼（:class:`LazySpeech`）：
# 按下时要是正在念一条汇报，等它念完再去问进度，念出来的才是此刻的真话。
PROGRESS_DIGIT = "3"
REPEAT_DIGIT = "0"
# 按 0 让正在念的那条从头来：这么短的间隔里又按了一次，当作同一下（连按去重）。
RESTART_DEBOUNCE_SECONDS = 0.8
# 进度 / 重听排着队时，有一条汇报已经认领了（或者 task 事件说马上要念）：先让它念，
# 最多等这么久（比「等汇报被认领」的 5 秒兜底多一点）。
LAZY_WAIT_FOR_REPORT_SECONDS = 6.0
LAZY_KEY_FAILED = t("lazy_key_failed", LANG_ZH)

# 半双工「为什么此刻门关着」的几种理由（:meth:`CallSession._half_duplex_hold`）。
# 前四种状态栏都写「agent 在说」，最后一种写「在想」。
HOLD_SAYING = "在合成或推送"
HOLD_CLAIMED = "汇报已认领，准备念"
HOLD_PLAYOUT = "手机还在播"
HOLD_GUARD = "回声保护期"
HOLD_EXPECTING = "等汇报被认领"


# 回放留着的音频时一次吐多大一片（Player 自己按 20ms 切帧限速）。
REPLAY_CHUNK_BYTES = 3200


class _Tee:
    """一句话的音频源，可以从头再读一遍（按 0 从头重念，2026-10-01）。

    底下的生成器（TTS 流或者留着的 PCM）只读一次；读过的片段存在 ``chunks`` 里，
    每个 :meth:`reader` 都从第 0 片开始：先吐存着的，吐完了再去底下要新的。
    ``complete`` = 底下那条流正常读到了头（没被撤回、没被关掉）。
    """

    def __init__(self, source: AsyncIterator[bytes]) -> None:
        self._source = source
        self.chunks: list[bytes] = []
        self.complete = False
        self._ended = False
        self._lock = asyncio.Lock()

    async def reader(self) -> AsyncIterator[bytes]:
        index = 0
        while True:
            if index < len(self.chunks):
                yield self.chunks[index]
                index += 1
                continue
            if self._ended:
                return
            async with self._lock:
                if index < len(self.chunks) or self._ended:
                    continue
                try:
                    chunk = await self._source.__anext__()
                except StopAsyncIteration:
                    self._ended = True
                    self.complete = True
                    return
                except BaseException:
                    self._ended = True
                    raise
                self.chunks.append(chunk)

    async def aclose(self) -> None:
        self._ended = True
        aclose = getattr(self._source, "aclose", None)
        if aclose is not None:
            await aclose()


@dataclass(eq=False)
class _AsrOpening:
    """一条正在后台开的 ASR 请求（2026-10-03 第二轮）。

    真机：火山开一条请求要 1.5~5 秒（慢在 TLS 握手），以前读音频的循环全程等着它——
    持续通话里积压的几秒音频开好后一口气过门、紧接着发结束包，链路慢的时候 2 秒里
    一个字都没回来，整句白说（退出会话再进来的第一句最容易撞上：那一刻的握手最慢）。
    现在请求放到后台开，读循环照常收帧、过 VAD、过门；这段时间要送 ASR 的音频按顺序
    攒在 ``backlog`` 里，开好后原样补送，补完才改成直送。
    """

    request: int | None
    started: float
    utterance: int | None = None
    backlog: list[bytes] = field(default_factory=list)
    # 补送完了（之后的音频直送）。
    drained: bool = False
    # 这一句被丢弃了（挂断时没说完）：别开了 / 开好了也不补送。
    discarded: bool = False
    task: asyncio.Task | None = None
    # 开之前要等它收完的上一条请求（开的那一刻就定下来：之后才排上的收尾是这一条
    # 自己的，等它就是自己等自己）。
    previous_close: asyncio.Task | None = None

    @property
    def backlog_seconds(self) -> float:
        return round(sum(len(b) for b in self.backlog) / (SAMPLE_RATE * SAMPLE_WIDTH), 2)


@dataclass(eq=False)
class ReportTopic:
    """一条播报说的是哪件事：哪个任务、念的时候它在哪个状态。

    播报从「分发器拿到它」到「念完」这整段都挂在会话上（:meth:`CallSession.track_report`），
    期间那件事一旦过时就被 :meth:`CallSession.retract` 标记：还没开念的不念，
    念到一半的立刻停。``confirmation`` 是紧跟着念的那句决定确认（``None`` = 不念，
    比如按住打断——用户正拿着话筒说新指令）。
    """

    task_id: str
    status: str
    session_id: str | None = None
    stale: bool = False
    confirmation: str | None = None
    reason: str = ""
    # 确认句是不是「不知道具体决定、只好说个笼统的」。本连接自己的决定晚到一步时
    # 可以换成准确的那句（前提是还没开念）。
    generic: bool = False
    # 走完了「念 → 撤回检查 → 确认句」这一段：再撤回它已经没人替它念确认了。
    closed: bool = False
    retracted: asyncio.Event = field(default_factory=asyncio.Event)
    # report：分发器念的汇报 / 请求（以及按 0 重听它）；progress：按 3 念的进度
    # （2026-10-01）。进度说的是「那个任务此刻在 status」，任务一换状态它就过时了
    # （:meth:`CallSession.retract_progress`）；说的是「在等你批准」的那种进度同时也
    # 是一条「等你决定」，决定下来照样按 :meth:`CallSession.retract` 撤回、念确认。
    kind: str = "report"

    @property
    def is_decision(self) -> bool:
        return self.status in DECISION_STATUSES


@dataclass(eq=False)
class SpeechItem:
    """一段要念的话，以及怎么念（2026-10-01 第九轮）。

    - ``audio``：有就直接回放这段 PCM，不走 TTS（按 0 重听、连按 3 进度没变）；
    - ``topic``：这段话说的是哪件事，过时了就撤回（见 :class:`ReportTopic`）；
    - ``remember``：完整念完之后把这段音频交回去（下次重听直接回放）。被打断、
      被撤回、挂断截掉的不交——半句话存下来以后每次都只念半句；
    - ``restartable``：念着的时候按 0 从头重念它（汇报、请求、进度都是；
      「还没有可以重听的内容」这种固定句不是）。
    """

    text: str
    audio: bytes | None = None
    topic: ReportTopic | None = None
    remember: Callable[[bytes], None] | None = None
    restartable: bool = True


@dataclass(eq=False)
class LazySpeech:
    """按 3 / 按 0 的回话：**拿到播放锁之后**才调 ``prepare`` 现查现拼（2026-10-01）。

    ``prepare`` 返回 ``None`` = 什么都不念。
    """

    prepare: Callable[[], Awaitable[SpeechItem | None]]


Responder = Callable[[str], Awaitable[str | None]]
# (是否在持续通话中, 阶段)
CallStateHook = Callable[[bool, str], Awaitable[None]]
DtmfHandler = Callable[[str], Awaitable["str | LazySpeech | None"]]
# App 字幕回推用的钩子，SIP 路径不传（AudioSocket 没有文本信道）。
AsrHook = Callable[[Transcript], Awaitable[None]]
SayHook = Callable[[str], Awaitable[None]]


def _topic_frame(topic: ReportTopic | None) -> dict | None:
    """``say`` 帧里的 ``topic``：这句说的是哪件事（手机只拿来记日志 / 以后做界面）。"""
    if topic is None:
        return None
    return {"task_id": topic.task_id, "status": topic.status, "kind": topic.kind}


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
        greeting: str = t("greeting", LANG_ZH),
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
        call_vad_factory: Callable[[], VoiceActivityDetector] | None = None,
        call_greeting: str = "",
        call_preroll_ms: int = 300,
        call_hangover_ms: int = 1500,
        call_unmute_guard_ms: int = 600,
        call_uplink_ready_frames: int = UPLINK_READY_FRAMES,
        on_call_state: CallStateHook | None = None,
        on_notice: Callable[[str], Awaitable[None]] | None = None,
        agent_state: Callable[[], str | None] | None = None,
        on_interrupt: Callable[[], Awaitable[None]] | None = None,
        on_say_abort: Callable[[str], Awaitable[None]] | None = None,
        on_call_started: Callable[[], None] | None = None,
        lazy_digits: frozenset[str] = frozenset(),
        client_asr: bool = False,
        on_asr_mode: Callable[[bool], Awaitable[None]] | None = None,
        on_utterance_drop: Callable[[str, str], Awaitable[None]] | None = None,
        on_client_utterance: Callable[[], None] | None = None,
        client_tts: bool = False,
        on_say: Callable[[dict], Awaitable[None]] | None = None,
        on_tts_mode: Callable[[bool], Awaitable[None]] | None = None,
        on_client_tts_usage: Callable[[int, str | None], None] | None = None,
        server_asr: bool = True,
        on_speech_unavailable: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        # ── 云端识别没配（2026-11-29）──────────────────────
        # ``server_asr=False``：火山凭据空着，网关这边听不了（AsrSession 自己也一条连接都不开）。
        # 持续通话里音频不喂 VAD（喂了也开不出识别请求，白算），开通话 / 切回火山识别时
        # 经 ``on_speech_unavailable`` 告诉 App 一声（ws_server 那边一条连接只发一次）。
        # 手机本机识别那条路不受影响。
        self._server_asr = bool(server_asr)
        self._on_speech_unavailable = on_speech_unavailable
        # ── 手机本机播报（2026-10-21，docs/2026-10-21-手机本机播报.md）──────
        # 开着时网关**不调火山 TTS、不推下行音频**：每句话发一帧 ``say``，手机合成、播放，
        # 「念完」以手机回的 ``say_ack done`` 为准。话筒优先级 / 让位、撤回、按 0 / 按 3、
        # 半双工、回声兜底这些一行不换——换掉的只是「播放器」（见 client_speech 模块）。
        # 只在按住说话模式（App）下、并且接了 on_say 钩子时可用。
        self._on_say = on_say
        self._client_tts = bool(client_tts) and vad is None and on_say is not None
        self._on_tts_mode = on_tts_mode
        self._on_client_tts_usage = on_client_tts_usage
        self._client_speech = ClientSpeechPlayer(self._send_say, logger=log)
        # 播报首包延迟（火山 / 手机两条路同口径，见 latency 模块）。
        self._speech_latency = SpeechLatencyBook()
        # ── 手机本机识别（2026-10-20）──────────────────────
        # 开着时手机不送音频、改送识别好的字（UtteranceStart / ClientTranscript）；
        # 门、半双工、静音 / 挂断丢半句、回声兜底、按键这些照旧由这里的状态机说了算，
        # 只是输入从「一帧帧音频」换成「一句句字」。**一条火山 ASR 连接都不开**
        # （含备用连接），见 prewarm_asr / _finish_utterance。只在按住说话模式（App）下可用。
        self._client_asr = bool(client_asr) and vad is None
        self._on_asr_mode = on_asr_mode
        self._on_utterance_drop = on_utterance_drop
        self._on_client_utterance = on_client_utterance
        # 手机给的这一句编号 → 网关内部的请求号（负数，和火山的请求号不打架）。丢弃 /
        # 替换这些按请求号认的老规矩原样适用。
        self._client_utts: dict[str, int] = {}
        self._client_next_request = 0
        # 正在进行的那一句（已认、定稿还没来）。
        self._client_open: str | None = None
        # 这一句的定稿到了没有（松手时到了就不用再等）。
        self._client_sentence_final = False
        # 手机的定稿排到这里，由单独的任务交给和火山同一套处理（_on_transcript）。
        self._client_results: asyncio.Queue[Transcript | None] = asyncio.Queue()
        self._client_audio_dropped = 0
        # 识别延迟的账（两条路同名字段，见 latency 模块）。
        self._latency = LatencyBook()
        # ── 按 3 进度 / 按 0 重听（2026-10-01 第九轮）────────────
        # 这几个键的 dtmf_handler 回的是 LazySpeech：排在播放锁上，轮到了才现查现念；
        # 念着汇报时按 0 从头重念这一条、按 3 排到它后面；连按去重。App 路径传
        # {"3", "0"}，SIP 路径不传（照老规矩）。
        self._lazy_digits = lazy_digits
        # 已经按下、还没轮到念的键（同一个键再按一次就丢掉）。
        self._lazy_queued: set[str] = set()
        # 正在念的是哪个键的回话。
        self._lazy_current: str | None = None
        # 此刻正在念的那句能不能被按 0 从头重念：能就是一个 Event，置位即重来。
        self._current_restart: asyncio.Event | None = None
        self._restart_at = 0.0
        # ── 过时的播报要撤回（2026-09-29）────────────────────
        # 排着队 / 正在念的播报各自说的是哪件事，见 ReportTopic。
        self._topics: list[ReportTopic] = []
        # task_id → 撤回时刻：本连接自己的决定晚一步到时，别再念一遍确认。
        self._recent_retractions: dict[str, float] = {}
        # task_id → 截止时刻：有一条汇报马上要念（见 EXPECT_REPORT_SECONDS）。
        self._expected_reports: dict[str, float] = {}
        # task_id → 认领次数：分发器已经拿到这条汇报、正在合成 / 念（2026-09-29）。
        # 认领着的时候门关着，直到它念完（再加回声保护期）——不看任何计时器。
        self._claimed_reports: dict[str, int] = {}
        # agent 最近念过的几句，回声兜底用（见 echo_guard）。
        self._recent_speech = RecentSpeech()
        # 这一句是门自己开的（VAD 听到人声）时，门开的时刻；按住说话 / 按住打断
        # 开的是 None——那是用户明确按了按钮，不做回声比对。
        self._heard_onset: float | None = None
        # 半双工按时间放开（手机播完、保护期过完）时补发一帧状态的定时器。
        self._hold_recheck: asyncio.Task | None = None
        self._hold_recheck_at = 0.0
        # 一句话作废了：告诉 App 把已经缓冲的也清掉（ws_server 接成 say_abort 帧）。
        self._on_say_abort = on_say_abort
        # ── 挂断即撤回（2026-09-30 问题 2）────────────────────
        # 这一通持续通话挂断时置位（每通电话一个新的）。排着队、还没开念的话要是属于
        # 刚挂断的那通电话，就不念了；正在念的那句由 ``_current_say_cut`` 当场停。
        self._call_ended_event: asyncio.Event | None = None
        # 此刻正在念的那句：挂断时置位 → 当场停、给 App 发 say_abort。
        self._current_say_cut: asyncio.Event | None = None
        # 上一次 _say_locked 是不是被挂断截掉了（汇报据此不销账，见 REPORT_CUT）。
        self._last_say_cut = False
        # 对端已经断了（只有 WS 会置位）：汇报不念、不销账。
        self._peer_gone = False
        # 正在念的这条汇报被手机挂掉了（:meth:`cut_report`）。
        self._report_abandoned = False
        # 这一句（门开的那一刻 / 按住打断按下时）是哪一通电话里说的：挂断之后才派出去
        # 的话，回话不念（只派活），免得「收到，我这就去办」追着用户响到下一通电话里。
        self._heard_call: asyncio.Event | None = None
        # 每条识别请求开的那一刻上面这两样是什么（请求号 → (门开的时刻, 哪一通电话)，
        # 2026-12-03）。上面那两个是「一次性」的：第一条定稿派出去就清掉。可火山一帧
        # 响应里能一下子定稿好几句（门关之后「文件都看过了。」「汇报完毕。」一起定稿），
        # 第二句到的时候一次性的已经被第一句用掉了——不过回声兜底、挂断了回话照念。
        # 定稿按自己的请求号查这里，查不到才退回一次性的。
        self._request_heard: dict[int, tuple[float | None, asyncio.Event | None]] = {}
        # 进入持续通话时调（ws_server 接到播报分发器上：挂断时没念完的汇报，重拨进来
        # 当场接着念，不等轮询、不等冷却）。
        self._on_call_started = on_call_started
        # 此刻正在念的那句属于哪条播报（没有就是 None）。
        self._saying_topic: ReportTopic | None = None
        # ── 按住打断（2026-09-28）──────────────────────────
        # 这条连接绑着的 agent 会话此刻什么状态（idle / running / waiting）。
        # 持续通话的门看它：任务在跑时门关着（见 gate.voice_gate_open）。
        self._agent_state = agent_state
        # 「停下当前任务」。按住打断时在后台调，不堵读音频的循环。
        self._on_interrupt = on_interrupt
        self._interrupt_tasks: list[asyncio.Task] = []
        # 持续通话里正按着「按住打断」：音频绕过门，像按住说话一样直送 ASR。
        self._call_ptt = False
        # ── 持续通话（2026-09-28）──────────────────────────
        # 只在按住说话模式（WS）下可用：同一条连接收到 call_start 就切进来，
        # call_end 切回去。VAD 按需才建（模型加载要一百来毫秒，按住说话用不着）。
        self._call_vad_factory = call_vad_factory
        self._call_vad: VoiceActivityDetector | None = None
        self._call_greeting = call_greeting
        # 这条连接的语言（2026-11-28）：zh / en。ws_server 在 hello / set_language 时设。
        self.lang = LANG_ZH
        self._call_preroll_ms = call_preroll_ms
        self._call_hangover_ms = call_hangover_ms
        self._call_unmute_guard = call_unmute_guard_ms / 1000
        self._on_call_state = on_call_state
        self._call_active = False
        # 通话里临时静音（2026-10-13，``mute`` 帧）：App 静音期间不送音频；万一还有
        # 帧进来（老 App / 帧在路上），一律扔掉、不喂 VAD（2026-10-15 起按着按住打断
        # 也一样——静音时按住打断在 App 上按不动）。挂断、新的一通电话都回到不静音。
        self._call_muted = False
        self._muted_dropped = 0
        # 上一次取消静音的时刻（monotonic）：5 秒上行体检从这一刻起重新数（2026-10-15）。
        self._unmuted_at: float | None = None
        # 正在接通（PHASE_CONNECTING）：手机的麦克风送来真声音了没有、问候语还等着念没有。
        self._uplink_ready = True
        self._uplink_real_run = 0
        # 0 = 不等（单测里专测门的那些用例用它，省得每条都先灌 5 帧真声音）。
        self._uplink_ready_frames = max(0, call_uplink_ready_frames)
        self._greeting_pending = False
        self._gate: SpeechGate | None = None
        # 上一句念完的时刻：念完之后再闭门一小会儿，等手机那头的回声尾巴散掉。
        self._last_say_end: float | None = None
        # 正在把一句话交给 responder（「在想」）。
        self._acting = 0
        self._published_state: tuple[bool, str] | None = None
        # 通话状态一帧一帧按顺序发；上一帧被取消、可能没发出去（见 _publish_call_state）。
        self._call_state_lock = asyncio.Lock()
        self._call_state_unsent = False
        self._call_tasks: list[asyncio.Task] = []
        # ── 上行的账（2026-09-28，iPhone「语音没被识别」之后加的）────────
        # 这一句（按住一次 / 开门到关门一次）从 App 收到多少、送进 ASR 多少。
        self._utt: UtteranceTally | None = None
        # 这一句的 ASR 请求开出来没有。按住说话改成**收到第一帧音频才开**：
        # 一帧都没来就不开，省掉一次必然报 `fail to resample` 的空请求。
        self._utt_opened = False
        # ── 没说完就挂断：丢弃（2026-10-01，用户否决第八轮「照常派活」）────
        # 这一句（含「等尾巴时又开口」续上的）开过哪几条 ASR 请求（``request_no``）。
        self._sentence_requests: list[int] = []
        # 被丢弃的那几句的请求：已经在路上的识别结果按 ``Transcript.request`` 扔掉。
        self._dropped_requests: set[int] = set()
        # 这一句最近一条中间结果（丢弃时写进日志：丢的是什么）。
        self._utt_partial = ""
        # ── 持续通话吞字（2026-10-03）────────────────────────
        # 这通电话里门开过第几句（日志里的「句号」，和 ASR 的「请求号」一起打）。
        self._call_utt_no = 0
        # 上行连着几帧全 0、这一段在日志里打过「开始」没有。
        self._zero_run = 0
        self._zero_run_logged = False
        # 这一句（含续上的）门开着送进 ASR 的音频，和它们来自哪几条请求。续上时整段
        # 补进新请求，那几条请求的结果作废（「被替换」，不是「被丢弃」）。
        self._sentence_audio = bytearray()
        self._carry_requests: list[int] = []
        self._superseded_requests: set[int] = set()
        # 被替换的那几条请求出过的定稿：新请求要是一个字都没回来，退回用它们。
        self._superseded_texts: list[str] = []
        # 开门那一刻算好、要垫在第一段音频前面的前文。
        self._pending_carry = b""
        # 这一通持续通话的上行账。
        self._call_stats: CallUplinkStats | None = None
        # 给 App 送一句人话（ws_server 接成 error 帧，横幅上显示）。
        self._on_notice = on_notice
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
        # 持续通话：最近一条定稿攒下之后，门里又过了人声没有（2026-12-22，见门关那一支）。
        self._voiced_since_final = False
        # 每条攒着的定稿来自哪条 ASR 请求（和 _ptt_pending 一一对应）。
        self._ptt_pending_from: list[int | None] = []
        self._ptt_flush: asyncio.Task | None = None
        self._ptt_dropped = 0
        # 按住说话模式下的节拍器，见 PTT_TICK_MS。它只管那道「按住超时」的闸，
        # 不再往 ASR 喂任何东西。
        self._ptt_ticker: asyncio.Task | None = None
        # 松手后收 ASR 请求的那个任务。不能在读事件的循环里直接 await ——
        # 收尾要等服务端把最后一句吐回来（最多 FINAL_RESULT_TIMEOUT），
        # 堵在那儿的话这期间的入向事件全都读不到。
        self._ptt_close: asyncio.Task | None = None
        # 最近一次在后台开的 ASR 请求（见 _AsrOpening）。
        self._asr_opening: _AsrOpening | None = None
        # 往同一条 ASR 上行流里动手的有好几处（读音频、按下开请求、松手收请求），
        # 而 AsrSession 那几个方法内部都有 await。交错进去会把分片序号写乱，
        # 服务端看到的是一条乱序的流。一把锁按住所有写者即可。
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
        # 2026-10-06 B3：换成带优先级的「话筒」——决策确认 > 回话 > 要你批准 > 汇报 >
        # 进度 / 重听，高的能打断正在念的低的（规则表见 speech_floor 模块）。
        self._speaking = SpeechFloor(on_preempt=self._note_preempt)
        # 上一次 _say_locked 是不是给更要紧的话让了位（停在半路）。
        self._last_say_preempted = False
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
        self._client_speech._log = self._log

    async def run(self) -> None:
        started = time.monotonic()
        self._log.info("通话开始")
        reader: asyncio.Task | None = None
        consumer: asyncio.Task | None = None
        client_consumer: asyncio.Task | None = None
        try:
            # 读音频必须**第一件事**就开始，不能等预热和问候语说完。
            # 两个原因，任一都是致命的：
            #   1. ASR 连接建立后若长时间收不到音频包，服务端会判定会话超时
            #      并断开（错误码 45000081）。预热 5 秒加问候语 3 秒足以触发。
            #   2. 用户可能在问候语还没说完时就开口，那时就该能听见并打断。
            reader = asyncio.create_task(self._read_inbound(), name="call-reader")
            consumer = asyncio.create_task(self._consume_transcripts(), name="call-brain")
            # 手机本机识别的定稿走另一条队列（2026-10-20），处理逻辑和火山的是同一份。
            client_consumer = asyncio.create_task(
                self._consume_client_transcripts(), name="call-brain-client"
            )
            if self._ptt_mode:
                # 电话路径不需要：那边没有「按住」这回事，也就没有按太久一说。
                self._ptt_ticker = asyncio.create_task(
                    self._ptt_tick(), name="ptt-ticker"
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
            # 手机本机识别的那条队列同样收尾：断线前已经到了的定稿照常处理完。
            self._client_results.put_nowait(None)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(consumer, client_consumer), timeout=10.0
                )
        except Exception:
            self._log.exception("会话异常")
        finally:
            for task in (
                *self._dtmf_tasks,
                *self._call_tasks,
                *self._interrupt_tasks,
                self._ptt_flush,
                self._ptt_close,
                self._asr_opening.task if self._asr_opening is not None else None,
                self._ptt_ticker,
                consumer,
                client_consumer,
                reader,
            ):
                if task and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            self._save_recording()
            self._log_latency_summary("连接结束")
            self._log.info("通话结束", seconds=round(time.monotonic() - started, 1))

    # ── 出向 ────────────────────────────────────────────

    async def _speak_opening(
        self,
        text: str,
        after,
        topic: ReportTopic | None = None,
        *,
        ended: asyncio.Event | None = None,
        remember: Callable[[bytes], None] | None = None,
    ) -> bool | str:
        """念一段话，念完了才做善后。

        「善后」对回电播报来说就是销账：呼叫没接通、播放中途失败都走不到这里，
        任务留在队列里等下一次。三步的顺序是有讲究的：

        1. 念（期间 ``_report_in_progress`` 挡着指令，音频通道不能被抢走，
           否则用户听到的就是"汇报中途结束"）；
        2. 无论念成没念成都把窗口关掉 —— 留着的话这通电话后面全程不收指令；
        3. 押后的那个按键补处理。丢了就回到"按 1 批准了，它却说没有要批准的
           任务"那个坑里。

        ``topic``（2026-09-29）：这段话说的是哪件事。念之前 / 念的途中那件事
        过时了（请求被决定掉了），就不念 / 立刻停，**同一把播放锁里**紧跟着念
        决定确认——中间不给别的话插进来，状态栏也不会在两句之间闪一下「在听」。
        过时的那一轮不销账：它已经不是那个状态了，销了反而可能把下一轮吞掉。

        **合成彻底失败也不销账**（2026-09-29 第七轮）：TTS 重连重试都用完了、
        一个字没念出来（或念到一半断了），以前照样 ``after()`` 销账，这条汇报
        就再也没人念。现在不销，返回 False，由上层（分发器）有限次重试。

        返回：这段话算不算送到了（False 只在合成彻底失败时）。

        **让位**（2026-10-06 B3）：要你批准的请求排在 :attr:`SpeechPriority.REQUEST`，
        汇报排在 :attr:`SpeechPriority.REPORT`。念着的时候来了更要紧的话（决策确认；
        汇报还会被请求打断），这一遍停下，**不丢**——排回队里，等那句念完从头再念
        （汇报 / 请求是新信息，不能因为被插了一句就没了）。让给一条还没排进来的请求
        （:meth:`yield_for_request`）时整条交还给分发器，返回 :data:`REPORT_YIELDED`。
        """
        spoken = True
        cut = False
        yielded = False
        priority = (
            SpeechPriority.REQUEST
            if topic is not None and topic.is_decision
            else SpeechPriority.REPORT
        )
        label = "请求" if priority is SpeechPriority.REQUEST else "汇报"
        try:
            while True:
                async with self._speaking.turn(priority, label) as turn:
                    preempted = False
                    if self._peer_gone or self._report_abandoned:
                        cut = True
                    elif topic is not None and topic.stale:
                        self._log.info(
                            "这条播报开念之前就过时了，不念",
                            t=self._t,
                            task=topic.task_id,
                            念的是=topic.status,
                            原因=topic.reason,
                        )
                    elif turn.preempted.is_set():
                        # 刚轮到它就有更要紧的话要念（还没开口）。
                        preempted = True
                    else:
                        # restartable：念着的时候按 0 = 从头重念这一条（2026-10-01）。
                        spoken = await self._say_locked(
                            text,
                            topic=topic,
                            ended=ended,
                            remember=remember,
                            restartable=True,
                            turn=turn,
                        )
                        cut = self._last_say_cut
                        preempted = self._last_say_preempted
                    if preempted and not (topic is not None and topic.stale) and not cut:
                        if turn.yielded:
                            self._log.info(
                                f"这条{label}让给马上要念的请求，交还分发器，请求念完再从头念",
                                t=self._t,
                            )
                            yielded = True
                            break
                        self._log.info(
                            f"这条{label}被更要紧的话打断，排回去，等那句念完从头再念",
                            t=self._t,
                            让给=turn.preempted_by.name if turn.preempted_by else None,
                        )
                        continue
                    if topic is not None:
                        if topic.stale and topic.confirmation and not cut:
                            confirmation = topic.confirmation
                            topic.generic = False  # 开念了，不再换
                            # 接在这一轮里念的确认句就是决策确认那一档，谁也不打断它。
                            turn.priority = SpeechPriority.CONFIRM
                            self._log.info(
                                "念决定确认", t=self._t, task=topic.task_id, 稿子=said(confirmation)
                            )
                            await self._say_locked(confirmation, turn=turn)
                        # 从这一刻起再撤回它，确认句就没人替它念了（见 retract 的返回值）。
                        topic.closed = True
                    break
            await self._publish_call_state()
        finally:
            self._report_in_progress = False
            if topic is not None:
                topic.closed = True
        stale = topic is not None and topic.stale
        if not (stale or yielded or cut) and not await self._peer_alive():
            # 音频推完了 / 手机没回执，可手机已经不在了：不能算念过。
            self._log.warning("汇报念完了但手机没应，当没念到", t=self._t)
            cut = True
        if yielded and not stale:
            # 没销账、也不算失败：分发器先念那条请求，再把它从头念一遍。
            await self._flush_deferred_digit()
            return REPORT_YIELDED
        if cut and not stale:
            # 挂断时没念完（2026-09-30 问题 2）：不销账——用户没听完，不能算念过；
            # 也不算合成失败（不转去重念 / 响铃），交给分发器等他重拨进来接着念。
            self._log.info("汇报没念完就挂断 / 断线了，不销账，之后再念", t=self._t)
            await self._flush_deferred_digit()
            return REPORT_CUT
        if not spoken and not stale:
            self._log.warning("这段没念出来（合成失败），不销账，留着重念", t=self._t)
        if after is not None and spoken and not stale:
            try:
                await after()
            except Exception:
                self._log.exception("开场白回调失败")
        await self._flush_deferred_digit()
        return spoken or stale

    async def _peer_alive(self) -> bool:
        if self._peer_gone:
            return False
        confirm = getattr(self.transport, "confirm_alive", None)
        return True if confirm is None else await confirm(PEER_ALIVE_TIMEOUT)

    def cut_report(self, reason: str) -> None:
        """手机接了又挂了：正在念的这条汇报当场停，按「没念完」处理（不销账）。"""
        if not self._report_in_progress:
            return
        self._log.info("停下正在念的汇报", t=self._t, 原因=reason)
        self._report_abandoned = True
        # 按 0 能重念的只有汇报 / 开场白：正在念的是别的话（插进来的确认）就不碰它。
        if self._current_restart is not None and self._current_say_cut is not None:
            self._current_say_cut.set()

    async def report(
        self,
        text: str,
        after=None,
        *,
        topic: ReportTopic | None = None,
        remember: Callable[[bytes], None] | None = None,
    ) -> bool:
        """会话中途插播一段播报稿（M6 的 WS 回拨）。

        和电话回拨「把播报稿当开场白念」是**同一套语义**，只是入口不同：那边
        是接通即念，这边是 App 接听之后在一条已经跑着的会话里念。共用
        :meth:`_speak_opening` 而不是各写一份，是因为那三步的顺序（封锁指令 →
        念完才销账 → 补按键）每一条都是踩出来的，两份必然会漂。

        念完还能接着追问：会话没有结束，麦克风还在，这正是「回拨不是单向
        通知」那句话在 App 链路上的落地。

        ``topic``：见 :class:`ReportTopic`。调用方最好在拿到这条播报的那一刻就
        :meth:`track_report`（ws_server 的 ``play_report`` 就是这么做的），这里
        没登记过的补登记。

        返回 False = 合成彻底失败、没销账（见 :meth:`_speak_opening`）。
        """
        self._report_in_progress = True
        self._report_abandoned = False
        ended = self._call_ended_event if self._call_active else None
        if topic is not None:
            self.track_report(topic)
            # 等的那条汇报开念了：保持期到此为止。
            self._expected_reports.pop(topic.task_id, None)
        try:
            return await self._speak_opening(text, after, topic, ended=ended, remember=remember)
        finally:
            if topic is not None:
                self.untrack_report(topic)

    # ── 过时的播报（2026-09-29）────────────────────────

    def track_report(self, topic: ReportTopic) -> None:
        """登记一条马上要念的播报。从这一刻起它说的那件事过时了就会被撤回。"""
        if topic not in self._topics:
            self._topics.append(topic)

    def untrack_report(self, topic: ReportTopic) -> None:
        with contextlib.suppress(ValueError):
            self._topics.remove(topic)

    def retract(
        self,
        *,
        task_id: str | None = None,
        session_id: str | None = None,
        all_decisions: bool = False,
        confirmation: str | None = None,
        generic: bool = False,
        reason: str = "",
    ) -> bool:
        """把说「等你决定」、而那个决定已经做了的播报撤回。

        按 ``task_id``（知道是哪个任务）、``session_id``（只知道那个会话不再等你了，
        老 task-server 只给这个）或 ``all_decisions``（按 5 开了自动批准，挂着的全批了）
        挑。还没开念的不念，念到一半的立刻停、App 那边的缓冲清掉，然后紧跟着念
        ``confirmation``（``None`` = 不念）。

        返回：有没有一条**还没走完**的播报接下了这次撤回——接下了，确认句就由
        它来念（排在被打断的那句后面、任何别的话前面）；没接下，调用方要确认
        的话自己念。已经撤回过的再撤回一次是空操作，除了一种情况：先到的是个
        笼统的确认（``generic``），后到的是准确的那句、并且还没开念——换成准确的。
        """
        absorbed = False
        for topic in list(self._topics):
            if not topic.is_decision:
                continue
            match = (
                all_decisions
                or (task_id is not None and topic.task_id == task_id)
                or (session_id is not None and topic.session_id == session_id)
            )
            if not match:
                continue
            if topic.stale:
                if not topic.closed:
                    absorbed = True
                    if topic.generic and confirmation and not generic:
                        topic.confirmation = confirmation
                        topic.generic = False
                continue
            topic.stale = True
            topic.confirmation = confirmation
            topic.generic = generic and confirmation is not None
            topic.reason = reason
            topic.retracted.set()
            self._recent_retractions[topic.task_id] = time.monotonic()
            speaking = self._saying_topic is topic
            self._log.info(
                "播报过时，撤回",
                t=self._t,
                task=topic.task_id,
                念的是=topic.status,
                原因=reason,
                正在念=speaking,
                接着念=confirmation,
            )
            if speaking:
                self._stop_playback()
            if not topic.closed:
                absorbed = True
        return absorbed

    def recently_retracted(self, task_id: str | None) -> bool:
        """这个任务刚被撤回过一条播报（确认已经有人念了）。"""
        if not task_id:
            return False
        at = self._recent_retractions.get(task_id)
        return at is not None and time.monotonic() - at < RECENT_RETRACTION_SECONDS

    async def expect_report(self, task_id: str, within: float = EXPECT_REPORT_SECONDS) -> None:
        """有一条汇报马上要念（任务做完 / 出错了，事件先到了）。

        保持期内门关着、状态栏写「在想」，不闪「在听你说」。只在通话里有意义。
        """
        if not self._call_active or not task_id:
            return
        deadline = time.monotonic() + within
        self._expected_reports[task_id] = deadline
        self._call_tasks = [t for t in self._call_tasks if not t.done()]
        self._call_tasks.append(
            asyncio.create_task(self._release_expectation(task_id, deadline), name="expect-report")
        )
        self._log.info("有一条汇报马上要念，先别开门", t=self._t, task=task_id)
        await self._publish_call_state()

    async def _release_expectation(self, task_id: str, deadline: float) -> None:
        await asyncio.sleep(max(0.0, deadline - time.monotonic()) + 0.01)
        if self._expected_reports.get(task_id) != deadline:
            # 认领了（或者被按住打断清掉了）：这个计时器和它再没关系。
            return
        self._expected_reports.pop(task_id, None)
        hold = self._half_duplex_hold()
        if hold is None:
            self._log.info("等的那条汇报没来，放开", t=self._t, task=task_id)
        else:
            # 放开只是「不再因为等汇报而关」；此刻别的理由还关着门。
            self._log.info(
                "等的那条汇报没来，放开（门仍关着）", t=self._t, task=task_id, 原因=hold
            )
        await self._publish_call_state()

    async def claim_report(self, task_id: str | None) -> None:
        """分发器拿到了这条汇报、马上开始合成（2026-09-29）。

        从这一刻起门跟着这条汇报走：合成中、念着、手机还在播、念完再加回声保护期，
        都关着；:data:`EXPECT_REPORT_SECONDS` 那个计时器不再管它。直到
        :meth:`release_report`。
        """
        key = task_id or ""
        self._expected_reports.pop(key, None)
        self._claimed_reports[key] = self._claimed_reports.get(key, 0) + 1
        if self._call_active:
            self._log.info("汇报认领了，合成到念完之前门都关着", t=self._t, task=task_id)
            await self._publish_call_state()

    async def release_report(self, task_id: str | None) -> None:
        """这条汇报念完了、被撤回了、或者合成失败了：门交还给别的条件。"""
        key = task_id or ""
        count = self._claimed_reports.get(key, 0) - 1
        if count > 0:
            self._claimed_reports[key] = count
        else:
            self._claimed_reports.pop(key, None)
        if self._call_active:
            await self._publish_call_state()

    def _expecting_report(self) -> bool:
        if not self._expected_reports:
            return False
        now = time.monotonic()
        for task_id, deadline in list(self._expected_reports.items()):
            if deadline <= now:
                self._expected_reports.pop(task_id, None)
        return bool(self._expected_reports)

    def _report_takes_keys(self) -> bool:
        """正在念的是一条「等你决定」的请求：按键**当场**处理，不押后。

        押后是为了汇报不被抢走音频通道；可「要你批准」这一句本身就是在等这个
        键——押到念完再批，等于逼用户把整句听完（真机：按了 1 没反应，念完才批）。
        """
        return any(t.is_decision and not t.stale for t in self._topics)

    async def say(
        self,
        text: str,
        *,
        topic: ReportTopic | None = None,
        call_ended: asyncio.Event | None | object = ...,
        priority: SpeechPriority = SpeechPriority.REPLY,
    ) -> None:
        """合成并播放一段话，边合成边播，全程可被打断。

        ``priority``（2026-10-06 B3）：这句排在哪一档。默认是一般回话（问候、回执、
        按键的其他回话）；决策确认传 :attr:`SpeechPriority.CONFIRM`。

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
        # call_ended：这句属于哪一通电话（按键在通话里按下、回话挂断之后才出来的，
        # 由 on_dtmf 在按下那一刻取好传进来；2026-10-01）。不传就按此刻算。
        if call_ended is ...:
            ended = self._call_ended_event if self._call_active else None
        else:
            ended = call_ended  # type: ignore[assignment]
        async with self._speaking.turn(priority, text[:20]) as turn:
            await self._say_locked(text, topic=topic, ended=ended, turn=turn)
        await self._publish_call_state()

    async def _say_locked(
        self,
        text: str,
        *,
        topic: ReportTopic | None = None,
        ended: asyncio.Event | None = None,
        audio: bytes | None = None,
        remember: Callable[[bytes], None] | None = None,
        restartable: bool = False,
        turn: Turn | None = None,
    ) -> bool:
        """:meth:`say` 的本体，调用方已经拿着播放锁。

        ``turn``（2026-10-06 B3）：调用方拿着的那一轮话筒。更要紧的话来了（``turn.preempted``），
        这句当场停、给 App 发 ``say_abort``；之后怎么办（丢掉 / 排回去从头念）由调用方看
        :attr:`_last_say_preempted` 决定。

        返回 False 只有一种情况：TTS 合成彻底失败（重连重试都用完了）。被打断、
        被撤回、到了花费上限只出文字、语音合成永久不可用（额度用完，2026-10-03）只出文字、
        对端挂断都算 True——那些不是「没念出来
        就该再念一遍」的情况。

        ``audio``（2026-10-01）：直接回放这段 PCM，不调 TTS（重听不再花钱）。
        ``remember``：从头到尾完整念完才把音频交回去。``restartable``：念着的时候
        按 0 从头重念（:meth:`request_restart`）——音频留在内存里从头再推一遍，
        合成不重来、不多花一个字。
        """
        # 网关自己的中文固定句（问候、确认、按键回话……）按这条连接的语言换（2026-11-28）。
        # 拼出来的稿子、task-server 给的稿子不在目录里，原样念。
        text = localize(text, self.lang)
        self._last_say_cut = False
        self._last_say_preempted = False
        preempt = turn.preempted if turn is not None else None
        if not text.strip():
            self._log.warning("没有内容可念", t=self._t)
            return True
        if ended is not None and ended.is_set():
            # 排着队的时候那通电话挂了（2026-09-30 问题 2）：这句是说给那通电话的
            # （回话、应答、汇报），挂了就不念——念出去会落进 App 的普通播放、甚至
            # 被带进紧跟着重拨的下一通电话里，两路声音叠在一起。
            self._log.info("这句属于刚挂断的那通电话，不念了", t=self._t, 稿子=said(text, 30))
            self._last_say_cut = True
            return True
        spoken = self._recent_speech.started(text)
        started = time.monotonic()
        first_byte: float | None = None
        synthesized = 0

        async def timed():
            nonlocal first_byte, synthesized
            # aclosing（2026-09-29 第七轮）：撤回 / 按住打断时合成**当场**收尾，
            # TtsClient 据此扔掉那条还在推半句话的连接。以前靠垃圾回收哪天
            # 关它，连接留着上一句的残帧，下一句握手读到它、重连，首包晚 10 秒。
            async with contextlib.aclosing(self._tts.synthesize(text)) as stream:
                async for chunk in stream:
                    if topic is not None and topic.stale:
                        # 撤回了：一个字节都别再往下送（开念前那一瞬撤回的也走这里）。
                        return
                    if first_byte is None:
                        first_byte = time.monotonic() - started
                        self._log.info("TTS 首包", t=self._t, 用时=round(first_byte, 2))
                        self._note_speech_latency(SPEECH_SOURCE_GATEWAY, int(first_byte * 1000))
                    synthesized += len(chunk)
                    yield chunk

        async def replay():
            nonlocal first_byte, synthesized
            assert audio is not None
            first_byte = 0.0
            for offset in range(0, len(audio), REPLAY_CHUNK_BYTES):
                if topic is not None and topic.stale:
                    return
                chunk = audio[offset : offset + REPLAY_CHUNK_BYTES]
                synthesized += len(chunk)
                yield chunk
                await asyncio.sleep(0)

        # 手机本机播报（2026-10-21）：不合成、不推帧，发 say 等手机念完。留着的音频
        # （服务端播报时录下的）这条路用不上——手机按字重新合成（系统语音不花钱）。
        client = self._client_tts
        if client:
            source = None
        elif audio is not None:
            self._log.info("直接回放留着的音频，不合成", t=self._t, 字节=len(audio), 稿子=said(text, 30))
            source = _Tee(replay())
        else:
            source = _Tee(timed())
        priority_value = int(turn.priority) if turn is not None else int(SpeechPriority.REPLY)
        player = self._client_speech if client else self.player

        def abort_id() -> str | None:
            # say_abort 带上手机那句的编号：手机只停这一句，晚到的不误伤下一句。
            return self._client_speech.current_id if client else None

        def start_play():
            if client:
                return self._client_speech.play(
                    text,
                    priority=priority_value,
                    kind=KIND_BY_PRIORITY.get(priority_value, "reply"),
                    topic=_topic_frame(topic),
                    fixed=is_fixed(text),
                )
            assert source is not None
            return self.player.play_stream(source.reader())

        # 挂断时当场停（2026-09-30 问题 2）：_stop_call 置位它。
        cut = asyncio.Event()
        self._current_say_cut = cut
        restart = asyncio.Event() if restartable else None
        self._current_restart = restart
        await self._notify_say_start(text)
        self._saying_topic = topic
        await self._publish_call_state()
        result = None
        ok = True
        restarts = 0
        # 这句的任务被取消了（2026-11-08）：最常见的是问候语念到一半用户退出了会话页
        # （ws_server 的 unbound() 取消 ws-greeting）。以前取消只停住了网关这头，
        # 手机本机播报那句没人叫停、App 缓冲里的服务端音频照样放完——「你好，我在」
        # 退出去了还在念。现在和撤回一样：发 say_abort（带编号）、清掉播放估计。
        cancelled = False
        try:
            while True:
                result = await self._play_retractable(
                    start_play, topic, cut=cut, restart=restart, preempt=preempt, player=player
                )
                if (
                    restart is not None
                    and restart.is_set()
                    and not cut.is_set()
                    and not (topic is not None and topic.stale)
                ):
                    # 按 0：从头重念这一条（2026-10-01）。App 先把缓冲清掉，再当成
                    # 新的一句从头推——字幕照样有一帧 say_start。
                    restart.clear()
                    restarts += 1
                    self._log.info("按 0：从头重念这一句", t=self._t, 第几次=restarts, 稿子=said(text, 30))
                    await self._notify_say_abort("重听，从头念", speech_id=abort_id())
                    self.player.drop_playout()
                    await self._notify_say_end()
                    await self._notify_say_start(text)
                    continue
                break
        except asyncio.CancelledError:
            cancelled = True
            raise
        except TtsBudgetExceeded:
            # 今天的合成字数到上限了：文字已经随 say_start 到了 App，
            # 这句只是不出声。人话横幅由 CachedTts 那边送。
            self._log.warning("今日合成用量到上限，这句只出文字", t=self._t, 字数=len(text))
            synthesized = -1
        except (ConnectionResetError, BrokenPipeError):
            # 用户挂断时 Asterisk 关掉 AudioSocket，正在 drain 的那一帧就炸。
            # 这是正常结束，记成 error 会让日志看起来「老是出故障」，真正的
            # 故障反而淹在里面 —— 实测 62 通电话里 7 次全是这个。
            self._log.info("对端已挂断，停止播报", t=self._t)
        except TtsFatalError as exc:
            # 语音合成永久不可用（额度用完、鉴权失败，或还在冷静期；2026-10-03）：
            # 和到了花费上限同一个处理——文字已经随 say_start 到了 App，这句只是
            # 不出声；汇报照常销账，不重念（重念也是同一个报错，白打一次火山）。
            # 人话横幅由 CachedTts 那边送。
            self._log.warning(
                "语音合成不可用，这句只出文字", t=self._t, 字数=len(text), 原因=exc.user_message
            )
            synthesized = -1
        except ClientTtsFailed as exc:
            # 手机本机播报一个字都没念出来（2026-10-21）：和火山合成彻底失败一个待遇——
            # 汇报不销账、交给分发器有限次重念。
            self._log.warning("手机没念出来这句", t=self._t, 字数=len(text), 原因=str(exc))
            ok = False
        except TtsError:
            # 合成彻底失败（TtsClient 已经重连重试过）。汇报据此不销账、稍后重念。
            self._log.exception("合成或播放失败")
            ok = False
        except Exception:
            self._log.exception("合成或播放失败")
        finally:
            self._saying_topic = None
            if self._current_say_cut is cut:
                self._current_say_cut = None
            if self._current_restart is restart:
                self._current_restart = None
            # 被打断时合成还开着：关掉它，别在后台接着要 TTS 的字。
            if source is not None:
                with contextlib.suppress(Exception):
                    await source.aclose()
            self._last_say_end = time.monotonic()
            hung_up = cut.is_set() and result is not PlaybackResult.COMPLETED
            stale = topic is not None and topic.stale
            preempted = (
                preempt is not None
                and preempt.is_set()
                and result is not PlaybackResult.COMPLETED
                and not stale
                and not hung_up
            )
            if stale:
                # 这句作废了：App 那边已经缓冲的也不许再响（say_end 之前到）。
                await self._notify_say_abort(topic.reason or "这句说的事已经过去了", speech_id=abort_id())
                self.player.drop_playout()
            elif hung_up:
                # 挂断了：当场停、App 那边缓冲的也清掉（它已经在收线，这一帧是保险）。
                self._log.info("挂断了，这句没念完就停", t=self._t, 稿子=said(text, 30))
                await self._notify_say_abort("挂断了", speech_id=abort_id())
                self.player.drop_playout()
            elif cancelled and result is not PlaybackResult.COMPLETED:
                # 这句不念了（任务被取消，见上面 cancelled 的注释）：手机那头当场停。
                # 连接已经断了的话 send_text 是空操作。
                self._log.info("这句被取消，没念完就停", t=self._t, 稿子=said(text, 30))
                await self._notify_say_abort("不念了", speech_id=abort_id())
                self.player.drop_playout()
            elif preempted:
                # 更要紧的话来了（2026-10-06 B3）：当场停、App 那边缓冲的清掉，话筒让出去。
                self._log.info(
                    "有更要紧的话，这句让位",
                    t=self._t,
                    稿子=said(text, 30),
                    让给=turn.preempted_by.name if turn and turn.preempted_by else None,
                )
                await self._notify_say_abort("让位给更要紧的话", speech_id=abort_id())
                self.player.drop_playout()
            elif client and result is PlaybackResult.INTERRUPTED and self._client_speech.last is not None and self._client_speech.last.outcome == "被打断":
                # 手机本机播报被按住说话 / 按住打断停下：手机多半已经自己清了播放，
                # 这一帧是保险（手机只停这个编号的那句，重复到达是空操作）。
                await self._notify_say_abort("打断", speech_id=abort_id())
            self._last_say_cut = hung_up
            self._last_say_preempted = preempted
            if (
                remember is not None
                and result is PlaybackResult.COMPLETED
                and source is not None
                and source.complete
                and not stale
                and not hung_up
                and not preempted
                and source.chunks
            ):
                # 从头到尾念完了：音频交回去，下次重听直接回放（2026-10-01）。
                try:
                    remember(b"".join(source.chunks))
                except Exception:
                    self._log.exception("留音频的回调失败")
            RecentSpeech.finished(
                spoken, max(self._last_say_end, self.player.playout_ends_at)
            )
            if client:
                self._log_client_say(text, result, started)
            elif synthesized >= 0:
                self._log_say_tally(text, synthesized, first_byte, result, started)
            await self._notify_say_end()
        return ok

    # ── 手机本机播报（2026-10-21）────────────────────────

    @property
    def client_tts(self) -> bool:
        return self._client_tts

    def _playing_now(self) -> bool:
        """正在出声：推帧中（服务端播报）或者在等手机念完（手机本机播报）。"""
        return self.player.is_playing or self._client_speech.is_playing

    def _stop_playback(self) -> None:
        """停下正在念的这句（撤回、按住说话、按住打断）。两种播放器都叫一声，没在念的是空操作。"""
        self.player.interrupt()
        self._client_speech.interrupt()

    async def _send_say(self, frame: dict) -> None:
        assert self._on_say is not None
        await self._on_say(frame)

    async def _set_client_tts(self, client: bool) -> None:
        """``tts_mode``：这条连接的播报改在手机上合成 / 改回火山。

        正在等手机念完的那句不硬停（手机切回火山时自己会停、回 ``aborted``）；
        从下一句起按新方式念。
        """
        if client and (not self._ptt_mode or self._on_say is None):
            self._log.warning("这条会话不支持手机本机播报，忽略 tts_mode", t=self._t)
            client = False
        if client != self._client_tts:
            self._client_tts = client
            self._log.info(
                "播报方式切换",
                t=self._t,
                播报="手机本机" if client else "火山（网关）",
                正在念=self._client_speech.is_playing,
            )
            if not client and self._client_speech.is_playing:
                # 手机说不念了：别把话筒吊在一句永远不会有回执的话上。
                self._client_speech.interrupt()
        await self._ack_tts_mode()

    async def _ack_tts_mode(self) -> None:
        if self._on_tts_mode is None:
            return
        try:
            await self._on_tts_mode(self._client_tts)
        except Exception:
            self._log.exception("on_tts_mode 钩子失败")

    def _on_say_ack(self, ack: SayAck) -> None:
        """手机回的 ``say_ack``：交给播放器替身；花了云端的字记一笔账；开念的那一刻打延迟。"""
        if ack.event == "started":
            self._log.info(
                "手机开念",
                t=self._t,
                speech=ack.speech_id,
                方式=PROVIDER_LABELS.get(ack.provider or "", ack.provider),
                首包毫秒=ack.first_audio_ms,
                退回原因=ack.fallback,
            )
        elif ack.event in ("aborted", "failed"):
            self._log.info(
                "手机停了这句" if ack.event == "aborted" else "手机没合成出来",
                t=self._t,
                speech=ack.speech_id,
                原因=ack.reason,
                已播毫秒=ack.played_ms,
            )
        pending = self._client_speech.current_id == ack.speech_id and self._client_speech.is_playing
        self._client_speech.on_ack(ack)
        if ack.event == "started" and pending:
            last = self._client_speech.last
            self._note_speech_latency(
                PROVIDER_LABELS.get(ack.provider or "", f"手机·{ack.provider or '?'}"),
                ack.first_audio_ms,
                round_trip_ms=last.gateway_first_ms if last is not None else None,
            )
        if ack.event == "done" or (ack.event in ("aborted", "failed") and ack.cloud_chars > 0):
            if self._on_client_tts_usage is not None:
                try:
                    self._on_client_tts_usage(ack.cloud_chars, ack.provider)
                except Exception:
                    self._log.exception("on_client_tts_usage 钩子失败")

    def _note_speech_latency(
        self, source: str, first_ms: int | None, *, round_trip_ms: int | None = None
    ) -> None:
        self._speech_latency.add(source, first_ms, round_trip_ms=round_trip_ms)
        self._log.info(
            "播报延迟", t=self._t, 来源=source, 首包毫秒=first_ms, 网关量毫秒=round_trip_ms
        )

    def _log_client_say(self, text: str, result: PlaybackResult | None, started: float) -> None:
        """手机本机播报那一句的账（对应服务端播报的 :meth:`_log_say_tally`）。"""
        last = self._client_speech.last
        self._log.info(
            "这句念完（手机合成）",
            t=self._t,
            speech=last.speech_id if last else None,
            字数=len(text),
            方式=PROVIDER_LABELS.get(last.provider or "", last.provider) if last else None,
            首包毫秒=last.first_audio_ms if last else None,
            已播毫秒=last.played_ms if last else None,
            云端字数=last.cloud_chars if last else 0,
            退回原因=last.fallback if last else None,
            结果=(last.outcome if last and last.outcome else (result.name if result else "异常")),
            用时=round(time.monotonic() - started, 2),
        )
        if last is not None and last.outcome == "念完" and looks_truncated(len(text), last.played_ms, self.lang):
            # 只有字数和毫秒，不带稿子（2026-12-06）。
            self._log.warning(
                "手机说念完了，可音频比字数短得多：这句的结尾多半没念出来",
                t=self._t,
                speech=last.speech_id,
                字数=len(text),
                已播毫秒=last.played_ms,
                每字毫秒=round(last.played_ms / max(1, len(text))),
            )

    def request_restart(self) -> bool:
        """按 0：正在念的是汇报 / 请求 / 进度的话，从头重念它（2026-10-01）。

        返回有没有接下（没有正在念的、或者正在念的是确认句这类，返回 False，
        调用方把「重听」排到后面）。刚重来过又按的（连按）接下但不再重来。
        """
        restart = self._current_restart
        if restart is None:
            return False
        now = time.monotonic()
        if restart.is_set() or now - self._restart_at < RESTART_DEBOUNCE_SECONDS:
            self._log.info("连按 0，当作同一下", t=self._t)
            return True
        self._restart_at = now
        restart.set()
        return True

    async def _play_retractable(
        self,
        start_play: Callable[[], Awaitable[PlaybackResult]],
        topic: ReportTopic | None,
        *,
        cut: asyncio.Event | None = None,
        restart: asyncio.Event | None = None,
        preempt: asyncio.Event | None = None,
        player: Player | ClientSpeechPlayer | None = None,
    ) -> PlaybackResult:
        """播一句可能中途作废的话：播报过时撤回了、或者挂断了，就停，不等念完。

        ``restart``（按 0 从头重念）也停，但**不取消**底下的合成：卡在等首包时
        取消会把 TTS 那条流一起掐断，重来就没东西可念了。等首包到了、推第一帧
        之前播放器自己看到打断就停（那时一个字都还没出去）。

        ``player``（2026-10-21）：服务端播报是 :class:`Player`（推帧），手机本机播报是
        :class:`~voice_gateway.client_speech.ClientSpeechPlayer`（发 ``say``、等手机念完）。
        停法同一套：先 ``interrupt()``、等一小会儿、再取消。
        """
        player = player if player is not None else self.player
        play = asyncio.create_task(start_play(), name="say-play")
        waits = [
            e
            for e in ((topic.retracted if topic is not None else None), cut, preempt)
            if e is not None
        ]
        stoppers = {asyncio.create_task(e.wait(), name="say-stop") for e in waits}
        restarter = (
            asyncio.create_task(restart.wait(), name="say-restart") if restart is not None else None
        )
        try:
            watch = {play, *stoppers}
            if restarter is not None:
                watch.add(restarter)
            done, _ = await asyncio.wait(watch, return_when=asyncio.FIRST_COMPLETED)
            if play in done:
                return play.result()
            if not (done & stoppers):
                # 只是按 0 要从头来：停下这一遍，合成留着。
                player.interrupt()
                done, _ = await asyncio.wait({play, *stoppers}, return_when=asyncio.FIRST_COMPLETED)
                if play in done:
                    return play.result()
            # 撤回了。先温和地停：正在推帧的话下一帧之前就停（20ms 内），不会把
            # 一帧写到一半；卡在等 TTS 首包上的话等不到，直接取消。
            player.interrupt()
            try:
                return await asyncio.wait_for(asyncio.shield(play), RETRACT_GRACE_SECONDS)
            except TimeoutError:
                play.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await play
                return PlaybackResult.INTERRUPTED
        finally:
            for stopper in stoppers:
                stopper.cancel()
            if restarter is not None:
                restarter.cancel()
            if not play.done():
                play.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await play

    async def _notify_say_abort(self, reason: str, *, speech_id: str | None = None) -> None:
        if self._on_say_abort is None:
            return
        try:
            if speech_id is not None:
                await self._on_say_abort(reason, speech_id=speech_id)
            else:
                await self._on_say_abort(reason)
        except Exception:
            self._log.exception("on_say_abort 钩子失败")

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
                if isinstance(event, AudioIn) and self._client_asr:
                    # 手机本机识别（2026-10-20）：手机不该送音频；真来了（帧在路上、老 App）
                    # 一律扔掉——不喂 VAD、不开火山、不花钱。
                    self._client_audio_dropped += 1
                    if self._client_audio_dropped == 1:
                        self._log.warning("本机识别模式下收到音频，丢掉（不开火山）", t=self._t)
                    continue
                if isinstance(event, AsrMode):
                    await self._set_client_asr(event.client)
                elif isinstance(event, TtsMode):
                    await self._set_client_tts(event.client)
                elif isinstance(event, SayAck):
                    # 回执处理炸了也不能拖垮读循环（读循环一停，整条连接就聋了）。
                    try:
                        self._on_say_ack(event)
                    except Exception:
                        self._log.exception("处理 say_ack 失败", speech=event.speech_id)
                elif isinstance(event, UtteranceStart):
                    await self._client_utterance_start(event)
                elif isinstance(event, ClientTranscript):
                    await self._client_transcript(event)
                elif isinstance(event, AudioIn) and self._call_active:
                    await self._call_audio(event.pcm)
                elif isinstance(event, AudioIn):
                    if self._ptt_mode and not self._ptt_active:
                        # 见 __init__ 里 _ptt_mode 的说明：这是回声环路的入口。
                        self._ptt_dropped += 1
                        if self._ptt_dropped == 1:
                            self._log.info("未按住时收到音频，丢弃", t=self._t)
                        continue
                    if self._ptt_mode and self._utt is not None:
                        self._utt.note_in(event.pcm)
                        if not self._utt_opened:
                            # 第一帧音频到了才开 ASR 请求（见 `_utt_opened`）。
                            self._utt_opened = True
                            await self._begin_utterance()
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
                elif isinstance(event, CallStart):
                    await self._start_call(greet=event.greet)
                elif isinstance(event, CallEnd):
                    await self._stop_call("App 挂断")
                elif isinstance(event, Mute):
                    await self._set_call_muted(event.muted)
                elif isinstance(event, TalkStart) and self._call_active:
                    # App 在通话中会把「按住说话」灰掉；真收到了也不认——两个
                    # 话筒开关同时开着，谁说了算就说不清了。
                    self._log.warning("持续通话中收到 talk_start，忽略", t=self._t)
                elif isinstance(event, TalkEnd) and self._call_active and not self._call_ptt:
                    self._log.debug("持续通话中收到 talk_end，忽略", t=self._t)
                elif isinstance(event, TalkInterrupt) and self._call_active and self._call_muted:
                    # 静音时 App 上的按住打断按不动（2026-10-15）；真收到了（老 App）也不认：
                    # 静音期间的帧一律扔掉，认了只会开一句空的、再报「没收到声音」。
                    self._log.warning("静音中收到 talk_interrupt，忽略（先取消静音再说话）", t=self._t)
                elif isinstance(event, TalkInterrupt):
                    await self._interrupt_and_listen()
                elif isinstance(event, TalkEnd) and self._call_ptt and event.discard:
                    await self._drop_call_ptt("被 App 强制松开（切后台），", "按住打断")
                elif isinstance(event, TalkEnd) and self._call_ptt:
                    self._log.info("松开按住打断，收掉这条 ASR 请求", t=self._t)
                    await self._release_call_ptt("按住打断")
                elif isinstance(event, TalkStart):
                    self._press_talk()
                elif isinstance(event, TalkEnd):
                    # 松手就是端点，而且现在是**说给服务端听的**端点：收 ASR
                    # 请求时发的是带负序列号的结束包，服务端收到就把最后一句
                    # 定稿吐回来，不用再等 end_window 那 800ms 静音。
                    #
                    # 以前这里既不补静音也不发结束包，纯靠保活静音一片片喂到
                    # ASR 自己判停 —— 那套保活正是烧光配额的元凶。
                    #
                    # 没按过 talk_start 的孤立 talk_end 仍然忽略。
                    if self._ptt_active and event.discard:
                        # App 替用户松的手（切后台 / 上滑退出）：没松手 = 没说完，丢掉。
                        await self._discard_utterance("被 App 强制松开（切后台），", "按住说话")
                    elif self._ptt_active:
                        self._log.info(
                            "松开说话，等手机送定稿"
                            if self._client_asr
                            else "松开说话，收掉这条 ASR 请求",
                            t=self._t,
                        )
                        self._end_ptt()
                        await self._finish_utterance("按住说话")
                    else:
                        self._log.debug("孤立的 talk_end，忽略", t=self._t)

                # 持续通话里音频一直在来、而人可能很久不说话：这道闸不管它，
                # 忘挂由 App 那头的空闲自动挂断兜住。
                if (
                    not self._call_active
                    and time.monotonic() - self._last_activity > MAX_CALL_SECONDS
                ):
                    self._log.warning("通话超过时长上限，主动挂断")
                    break
        finally:
            if getattr(self.transport, "confirm_alive", None) is not None:
                # WS 断了（2026-12-29）：不在持续通话里时，以前网关把剩下的音频推进一条死连接、
                # 照样销账，这条汇报就丢了。
                self._peer_gone = True
                if self._current_say_cut is not None:
                    self._current_say_cut.set()
            # 连接断了（2026-10-01）：和挂断一样判这句说完没有——门还开着 / 还按着就
            # 丢掉；说完了、定稿在路上的照常派（回话不念）。
            if self._call_active:
                await self._stop_call("连接断开", when="连接断开时")
            elif self._ptt_active and self._ptt_mode:
                await self._discard_utterance("连接断开时", "按住说话")
            # 收工前先把节拍器和还没跑完的收尾停掉：finish() 会把压着的那片
            # 当结束包发出去，此时若还有人在动这条上行流，结束包后面又冒出
            # 音频包，服务端直接报错。
            await self._stop_ptt_ticker()
            await self._await_utterance_close()
            # 音频没了说明对端挂断，让 ASR 吐出最后的定稿结果
            await self._asr.finish()

    def _press_talk(self) -> None:
        """按住说话按下（``talk_start``，或者 agent 闲着时的 ``talk_interrupt``）。"""
        # 按钮按下即打断，不看 barge_in_enabled —— 那个开关是为了
        # 压住 VAD 的回声误判，而按钮是物理事件，没有误判。
        self._ptt_active = True
        self._ptt_started_at = time.monotonic()
        self._last_activity = time.monotonic()
        if self._ptt_dropped:
            self._log.info("未按住期间丢弃的音频帧", t=self._t, frames=self._ptt_dropped)
            self._ptt_dropped = 0
        # 松手后的等待期内又按下：当作同一句话的续，攒着的不动。
        self._new_sentence()
        self._cancel_ptt_flush()
        # 按钮开的这条请求直送全部音频；门那边攒的前文到此为止（不跨按钮补音频）。
        self._sentence_audio = bytearray()
        self._carry_requests = []
        self._log.info(
            "按住说话", t=self._t, 正在播放=self._playing_now()
        )
        self._stop_playback()
        # 按下才开 ASR 请求——而且要等**第一帧音频真的到了**才开
        # （2026-09-28）。空闲时没有会话，按下了但 App 一帧都没送
        # 上来时也没有：那样的空请求只会换回一句 `fail to resample`。
        # 手机本机识别时没有音频的账可记（2026-10-20）。
        self._utt = None if self._client_asr else UtteranceTally()
        self._utt_opened = False
        self._client_sentence_final = False
        # 用户按着按钮说的：明确的意图，不做回声比对。
        self._heard_onset = None
        self._heard_call = None

    def _agent_state_now(self) -> str | None:
        if self._agent_state is None:
            return None
        try:
            return self._agent_state()
        except Exception:
            self._log.exception("agent_state 钩子失败")
            return None

    async def _interrupt_and_listen(self) -> None:
        """「按住打断」按下：停掉当前任务 → 停掉正在播的 TTS → 开始录新指令。

        停任务在后台做（一次本机 HTTP，几毫秒到几百毫秒）：不堵读音频的循环，
        用户按下之后的第一个音节照常进来。没有任务在跑就只当按住说话。
        """
        state = self._agent_state_now()
        busy = state in (AGENT_RUNNING, AGENT_WAITING)
        self._log.info(
            "按住打断",
            t=self._t,
            agent=state or "不知道",
            取消任务=busy,
            正在播放=self._playing_now(),
            持续通话=self._call_active,
        )
        if busy:
            # 用户要换件事：还在念 / 排着的「要你批准」作废，不念确认（他正拿着话筒）；
            # 「马上要念汇报」的保持也放开，别把他的话挡在门外。
            self.retract(all_decisions=True, reason="按住打断")
            self._expected_reports.clear()
        if busy and self._on_interrupt is not None:
            self._interrupt_tasks = [t for t in self._interrupt_tasks if not t.done()]
            self._interrupt_tasks.append(
                asyncio.create_task(self._run_interrupt(), name="talk-interrupt")
            )
        if not self._call_active:
            self._press_talk()
            return
        # 持续通话里：门要是开着（agent 闲着、你正说着一句），那句照常收尾；
        # 门关上并且要求先安静一下——松手之后别立刻被余音又顶开。
        gate = self._gate
        if gate is not None and gate.force_close() and self._ptt_active:
            self._end_ptt()
            await self._finish_utterance("按住打断之前那一句")
        elif self._client_asr and self._ptt_active and not self._call_ptt:
            # 本机识别：那一句由手机自己收尾、送定稿上来（照常派）。
            self._end_ptt()
        self._call_ptt = True
        self._press_talk()
        self._heard_call = self._call_ended_event
        await self._publish_call_state()

    async def _run_interrupt(self) -> None:
        assert self._on_interrupt is not None
        try:
            await self._on_interrupt()
        except Exception as exc:
            self._log.exception("按住打断：停任务失败", t=self._t)
            # 横幅上说人话：404 = 任务服务还是没有取消接口的旧进程，要重启。
            await self._notify(interrupt_failure_message(exc, self.lang))

    async def _drop_call_ptt(self, when: str, how: str) -> None:
        """持续通话里「按住打断」被 App 强制松开（切后台）：没松手 = 没说完，丢掉。"""
        self._call_ptt = False
        if self._gate is not None:
            self._gate.force_close()
        await self._discard_utterance(when, how)
        await self._publish_call_state()

    async def _release_call_ptt(self, how: str) -> None:
        """持续通话里「按住打断」松开（或超时被替它松开）：这一句收尾，门回到规则表。"""
        self._call_ptt = False
        if self._gate is not None:
            self._gate.force_close()
        if self._ptt_active:
            self._end_ptt()
        await self._finish_utterance(how)
        await self._publish_call_state()

    async def agent_state_changed(self) -> None:
        """绑着的 agent 会话状态变了（running / waiting / idle）：状态栏跟着变。

        门本身不用在这里动——下一帧音频进来时按新状态判（见 ``_call_audio``）。
        """
        if self._call_active:
            await self._publish_call_state()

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
        # 这个键是在哪一通电话里按的（2026-10-01）：回话挂断之后才出来的就不念了。
        ended = self._call_ended_event if self._call_active else None
        if digit in self._lazy_digits:
            await self._on_lazy_digit(digit, ended)
            return
        if (
            self._report_in_progress
            and not self._report_takes_keys()
            and digit not in IMMEDIATE_DIGITS
        ):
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
            # 决策确认（Urgent）最高档：插到最前面，正在念的汇报 / 进度 / 重听让位。
            priority = (
                SpeechPriority.CONFIRM if isinstance(reply, Urgent) else SpeechPriority.REPLY
            )
            await self.say(str(reply), call_ended=ended, priority=priority)

    async def _on_lazy_digit(self, digit: str, ended: asyncio.Event | None) -> None:
        """按 3 / 按 0（2026-10-01 第九轮）。规则表见决策记录第九轮。

        - 按 0，正在念的是汇报 / 请求 / 进度：从头重念这一条（不另排一遍）；
        - 同一个键已经排着、还没轮到：这一下丢掉（连按去重）；按 3 时正在念的就是
          进度：也丢掉（念的就是刚查的）；
        - 其余：排到播放锁上，**不押后、不插队**——正在念的汇报念完才轮到它，
          轮到了才现查现拼（:class:`LazySpeech`）。
        """
        if digit == REPEAT_DIGIT and self.request_restart():
            self._log.info("按 0：正在念的这条从头重念", t=self._t)
            return
        if digit in self._lazy_queued:
            self._log.info("连按去重：这个键的回话已经排着了", t=self._t, digit=digit)
            return
        if digit == PROGRESS_DIGIT and self._lazy_current == PROGRESS_DIGIT:
            self._log.info("连按去重：正在念的就是进度", t=self._t)
            return
        self._lazy_queued.add(digit)
        try:
            try:
                reply = await self._dtmf_handler(digit)  # type: ignore[misc]
            except Exception:
                self._log.exception("按键处理失败", digit=digit)
                reply = LAZY_KEY_FAILED
            if isinstance(reply, LazySpeech):
                await self._say_lazy(reply, digit, ended)
            elif reply:
                self._lazy_queued.discard(digit)
                await self.say(reply, call_ended=ended)
        finally:
            self._lazy_queued.discard(digit)

    async def _say_lazy(self, lazy: LazySpeech, digit: str, ended: asyncio.Event | None) -> None:
        """轮到了再拼、再念。一条汇报已经认领（或马上要念）时先让它。"""
        deadline = time.monotonic() + LAZY_WAIT_FOR_REPORT_SECONDS
        while (
            (self._claimed_reports or self._expecting_report())
            and not self._report_in_progress
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.02)
        # 进度 / 重听是最低一档（2026-10-06 B3）：汇报、请求、决策确认来了都让它们先念；
        # 正在念的时候被它们打断就**丢掉**（是回顾，想听再按），不排回去。
        async with self._speaking.turn(SpeechPriority.RECALL, f"按 {digit}") as turn:
            self._lazy_queued.discard(digit)
            if ended is not None and ended.is_set():
                self._log.info("按键是在刚挂断的那通电话里按的，回话不念了", t=self._t, digit=digit)
                return
            self._lazy_current = digit
            topic: ReportTopic | None = None
            try:
                try:
                    item = await lazy.prepare()
                except Exception:
                    self._log.exception("按键回话没拼出来", digit=digit)
                    item = SpeechItem(LAZY_KEY_FAILED, restartable=False)
                if item is None or not item.text.strip():
                    return
                if turn.preempted.is_set():
                    self._log.info(
                        "还没开念就有更要紧的话，这次的进度 / 重听丢掉（想听再按）",
                        t=self._t,
                        digit=digit,
                    )
                    return
                topic = item.topic
                if topic is not None:
                    self.track_report(topic)
                await self._say_locked(
                    item.text,
                    topic=topic,
                    ended=ended,
                    audio=item.audio,
                    remember=item.remember,
                    restartable=item.restartable,
                    turn=turn,
                )
                if self._last_say_preempted:
                    self._log.info(
                        "进度 / 重听被更要紧的话打断，丢掉（想听再按）", t=self._t, digit=digit
                    )
                    return
                cut = self._last_say_cut
                if topic is not None and topic.stale and topic.confirmation and not cut:
                    # 念的是「在等你批准」、途中决定了：同一把锁里紧跟确认句。
                    topic.generic = False
                    turn.priority = SpeechPriority.CONFIRM
                    self._log.info("念决定确认", t=self._t, task=topic.task_id, 稿子=said(topic.confirmation))
                    await self._say_locked(topic.confirmation, turn=turn)
            finally:
                self._lazy_current = None
                if topic is not None:
                    topic.closed = True
                    self.untrack_report(topic)
        await self._publish_call_state()

    def _note_preempt(self, turn: Turn, by: SpeechPriority) -> None:
        """话筒要求 ``turn`` 让位（:class:`SpeechFloor` 的回调）。念的那一边自己停。"""
        self._log.info(
            "有更要紧的话要念，正在念的这句让位",
            t=self._t,
            正在念=f"{turn.priority.name}·{turn.label}",
            新来的=by.name,
        )

    def yield_for_request(self, task_id: str | None) -> bool:
        """有一条「要你批准」马上要念（task 事件先到了，2026-10-06 B3）：正在念（或排着
        等念）的**汇报**让位。

        分发器一次只送一条：它正卡在这条汇报上，请求要等汇报让出来才会被分发。所以这里
        不是原地排队，而是让汇报停下、整条交还给分发器（:data:`REPORT_YIELDED`），分发器
        先念请求、再把汇报从头念一遍。进度 / 重听不归这里：请求排进来时自然打断它们。
        """
        floor = self._speaking
        candidates = [floor.holder, *floor.waiting]
        for turn in candidates:
            if turn is None or turn.priority is not SpeechPriority.REPORT:
                continue
            if not self._report_in_progress:
                return False
            turn.yielded = True
            self._log.info("要你批准的请求马上要念，正在念的汇报让位", t=self._t, task=task_id)
            floor.preempt(turn, SpeechPriority.REQUEST)
            return True
        return False

    def retract_progress(self, task_id: str | None, status: str | None) -> None:
        """按 3 念的进度说的那个任务换了状态（做完了、出错了、又要批准了）：撤回，
        不念确认——接下来那条汇报 / 请求由分发器照常念（2026-10-01）。

        「在等你批准」那种进度不归这里管：决定下来由 :meth:`retract` 撤回并念确认。
        """
        if not task_id or not status:
            return
        for topic in list(self._topics):
            if (
                topic.kind != "progress"
                or topic.stale
                or topic.task_id != task_id
                or topic.status == status
                or topic.is_decision
            ):
                continue
            topic.stale = True
            topic.confirmation = None
            topic.reason = f"进度过时：任务已经 {status}"
            topic.retracted.set()
            self._log.info(
                "进度过时，撤回",
                t=self._t,
                task=task_id,
                念的是=topic.status,
                现在=status,
                正在念=self._saying_topic is topic,
            )
            if self._saying_topic is topic:
                self._stop_playback()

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
            await self._on_transcript(transcript)

    async def _consume_client_transcripts(self) -> None:
        """手机本机识别的定稿（2026-10-20）：和火山的结果走同一份 :meth:`_on_transcript`。"""
        while (transcript := await self._client_results.get()) is not None:
            await self._on_transcript(transcript, from_client=True)

    async def _on_transcript(self, transcript: Transcript, *, from_client: bool = False) -> None:
        """一条识别结果（火山的，或手机本机识别的定稿）。只有定稿才当指令。

        ``from_client``：手机自己识别的——字幕不回推（手机上已经有了），延迟由手机量好
        带上来（见 :meth:`_client_transcript`），这里不再量。
        """
        if transcript.is_empty:
            return
        if transcript.definite and not has_words(transcript.text):
            # 只有标点的定稿 = 什么都没听到，和空定稿一样（2026-12-29）。
            self._log.info("定稿里没有字，当没听到", t=self._t, text=said(transcript.text, 40))
            return
        if self._is_dropped(transcript):
            return
        if self._is_superseded(transcript):
            return
        self._last_activity = time.monotonic()
        if not from_client:
            await self._notify_asr(transcript)

        request = getattr(transcript, "request", None)
        if not transcript.definite:
            self._utt_partial = transcript.text
            self._partial_count += 1
            first_ms = None if from_client else self._latency.partial(request, time.monotonic())
            # 首个中间结果说明 ASR 已经在出字了。它和定稿之间的差值
            # 就是端点检测的耗时，是判断"卡在哪"的关键一段。
            if self._first_partial_at is None or first_ms is not None:
                self._first_partial_at = time.monotonic()
                self._log.info(
                    "ASR 开始出字",
                    t=self._t,
                    请求号=request,
                    首字毫秒=first_ms,
                    text=said(transcript.text, 40),
                )
            else:
                self._log.debug("中间结果", text=said(transcript.text, 80))
            return

        self._definite_count += 1
        if self._is_dropped(transcript):
            # 推字幕那一下的工夫里，这一句被丢弃了（挂断时没说完）。
            return
        if not from_client:
            fields = self._latency.final(request, time.monotonic())
            if fields is not None:
                self._log.info("识别延迟", t=self._t, 请求号=request, **fields)
        if self._report_in_progress:
            # 汇报期间说的话不当指令。实测这时候 ASR 收到的基本都是听筒里
            # 漏回来的回声 —— 把自己念的内容当成新指令派出去过。
            self._log.info(
                "汇报中，这句话不当指令", t=self._t, text=said(transcript.text, 40)
            )
            return
        waited = (
            round(time.monotonic() - self._speech_ended_at, 2)
            if self._speech_ended_at
            else None
        )
        self._log.info(
            "听到（定稿）",
            t=self._t,
            说完后等待=waited,
            来源="手机" if from_client else "火山",
            text=said(transcript.text),
        )
        self._speech_ended_at = None

        if self._ptt_mode:
            if self._ptt_active:
                self._ptt_pending.append(transcript.text)
                self._ptt_pending_from.append(request)
                self._utt_partial = ""
                self._voiced_since_final = False
                self._log.info("按住中，定稿先攒着等松手", t=self._t)
                return
            # 松手后的尾巴到了，不用再等超时。
            self._cancel_ptt_flush()
            await self._act_on_heard(self._take_ptt_pending(transcript.text), request=request)
        else:
            await self._act_on(transcript.text)

    async def _act_on_heard(self, text: str, *, request: int | None = None) -> None:
        """一句听到的话要派出去之前，过一道回声兜底（2026-09-29）。

        只管**门自己开的**那种（持续通话里 VAD 听到人声）：按住说话 / 按住打断是
        用户明确按了按钮，不比。规则和取舍见 ``echo_guard`` 模块文档。

        ``request``：这条定稿的请求号。认得的请求按它开的那一刻记下的来（同一条请求
        的第二句定稿也照样过兜底，见 ``_request_heard``）；不认得的退回一次性的。
        """
        onset, self._heard_onset = self._heard_onset, None
        call, self._heard_call = self._heard_call, None
        if request is not None and request in self._request_heard:
            onset, call = self._request_heard[request]
        # 门自己开的那句都要比（挂断之后才收尾的也比，2026-09-30）。
        if onset is not None:
            echo = self._recent_speech.match(text, onset=onset)
            if echo is not None:
                self._log.warning(
                    "疑似回声，丢弃",
                    text=said(text),
                    t=self._t,
                    规则=echo.rule,
                    像的是=said(echo.spoken, 40),
                    开口距今=round(time.monotonic() - onset, 2),
                )
                await self._notify(ECHO_DROPPED_NOTICE)
                await self._publish_call_state()
                return
        # 这句是在哪一通电话里说的：挂断之后才派出去 / 派的路上挂断了的，照常派活，
        # 回话不念（2026-09-30 问题 2；挂断时没说完的那句已经丢掉了，走不到这里）。
        await self._act_on(text, call=call)

    async def _act_on(self, text: str, *, call: asyncio.Event | None = None) -> None:
        """把一句完整的话交给 responder，并念出回复。

        ``call``：这句是在哪一通持续通话里说的。那通电话挂断了（派之前、或者派的路上
        挂的）：话照样派出去（已经说完了，不白说），回话只进日志不念——念出去就是
        「收到，我这就去办」追着用户响到 App 的普通播放里、甚至被带进他紧跟着重拨的
        下一通电话。挂断时**没说完**的那句不会走到这里（2026-10-01，见 _discard_utterance）。
        """
        think_started = time.monotonic()
        self._acting += 1
        await self._publish_call_state()
        try:
            reply = await self._responder(text)
        except Exception:
            self._log.exception("responder 异常")
            reply = t("internal_error", self.lang)
        finally:
            self._acting -= 1
        if not reply:
            await self._publish_call_state()
        if reply and call is not None and call.is_set():
            self._log.info("挂断之后才派出去，回话不念", t=self._t, 回话=said(reply, 40))
            await self._publish_call_state()
            return
        if reply:
            self._log.info("开始合成", t=self._t, 思考耗时=round(time.monotonic() - think_started, 2))
            await self.say(reply, call_ended=call if call is not None else ...)
            self._log.info("播放完毕", t=self._t)

    # ── 按住说话 ────────────────────────────────────────

    async def _feed_asr(self, pcm: bytes) -> None:
        """往 ASR 送一段音频。所有写者都走这里，序号才不会被写乱。

        请求还在后台开（或者开好了、积压的还没补送完）：先按顺序攒着，由开请求的
        那个任务补送（见 ``_AsrOpening``）。
        """
        if self._utt is not None:
            self._utt.note_fed(pcm)
        opening = self._asr_opening
        if opening is not None and not opening.drained:
            if not opening.discarded:
                opening.backlog.append(pcm)
            return
        async with self._asr_feeding:
            await self._asr.feed(pcm)

    async def _begin_utterance(self) -> int | None:
        """按下说话 / 门开了：开一条 ASR 请求——**不等它开好**（2026-10-03 第二轮）。

        请求号当场要下来（挂断丢半句、续句替换都按号认），开请求本身放到后台：先等
        上一次的收尾跑完（两条请求在同一个 AsrSession 上重叠着开，序列号和去重键会
        互相踩），再开，再把这期间攒下的音频按顺序补送。读事件的循环一刻都不等。
        返回请求号（拿不到时 None，开好后再登记）。
        """
        if not self._ptt_mode:
            return None
        reserve = getattr(self._asr, "reserve_request", None)
        request = reserve() if callable(reserve) else None
        opening = _AsrOpening(
            request=request,
            started=time.monotonic(),
            utterance=self._call_utt_no if self._call_active and not self._call_ptt else None,
            previous_close=self._ptt_close,
        )
        if request is not None:
            self._register_request(request)
        self._latency.begin(request, opening.started)
        self._asr_opening = opening
        opening.task = asyncio.create_task(self._open_asr(opening), name="asr-open")
        return request

    def _register_request(self, request: int) -> None:
        if request not in self._sentence_requests:
            self._sentence_requests.append(request)
        if request not in self._request_heard:
            self._request_heard[request] = (self._heard_onset, self._heard_call)
            while len(self._request_heard) > REQUEST_HEARD_MAX:
                del self._request_heard[next(iter(self._request_heard))]
        if self._utt is not None:
            self._utt.request = request
        if self._call_active and not self._call_ptt:
            self._carry_requests.append(request)

    async def _open_asr(self, opening: _AsrOpening) -> None:
        try:
            previous = opening.previous_close
            opening.previous_close = None
            if previous is not None and not previous.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.shield(previous)
            if opening.discarded:
                return
            async with self._asr_feeding:
                if opening.request is not None:
                    await self._asr.begin_utterance(request=opening.request)
                else:
                    await self._asr.begin_utterance()
            if opening.request is None:
                request = getattr(self._asr, "request_no", None)
                if isinstance(request, int) and request > 0:
                    opening.request = request
                    if not opening.discarded:
                        self._register_request(request)
                        self._latency.begin(request, opening.started)
            if opening.discarded:
                return
            self._log.info(
                "识别请求开好了",
                t=self._t,
                句号=opening.utterance,
                请求号=opening.request,
                开请求用时秒=round(time.monotonic() - opening.started, 2),
                积压待补送秒=opening.backlog_seconds,
            )
            # 补送积压：补的工夫里新来的帧照样追加到 backlog，一直补到空为止；
            # 「补空了」和「改直送」之间没有 await，不会有帧插到前面去。
            while opening.backlog and not opening.discarded:
                chunk = opening.backlog.pop(0)
                async with self._asr_feeding:
                    await self._asr.feed(chunk)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._log.exception("后台开 ASR 请求失败", t=self._t, 请求号=opening.request)
        finally:
            opening.backlog.clear()
            opening.drained = True

    async def _await_opening(self, opening: _AsrOpening | None) -> None:
        """收尾 / 丢弃之前先等这条请求开好、积压补送完（结束包必须在所有音频之后）。"""
        if opening is None or opening.task is None or opening.task.done():
            return
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.shield(opening.task)

    def _new_sentence(self) -> None:
        """开口 / 按下：上一句已经收完（没有在等尾巴定稿）的话，这是新的一句。

        还在等尾巴时又开口是「同一句话的续」（见 ``_cancel_ptt_flush`` 的调用处）：
        之前那条请求也算这一句的，挂断时没说完要一起丢。
        """
        if self._ptt_flush is None or self._ptt_flush.done():
            self._sentence_requests = []
            self._utt_partial = ""
            self._sentence_audio = bytearray()
            self._carry_requests = []
            self._superseded_texts = []

    def _is_superseded(self, transcript: Transcript) -> bool:
        """这条结果来自一条「已经整段补进新请求」的旧请求：不用它，由新请求出字。

        它要是这句话还在进行中时到的定稿，留作兜底（新请求一个字都没回来时用）。
        """
        request = getattr(transcript, "request", None)
        if request is None or request not in self._superseded_requests:
            return False
        if transcript.definite and transcript.text.strip() and request in self._sentence_requests:
            self._superseded_texts.append(transcript.text)
            self._log.info(
                "旧请求的定稿不用（它的音频已补进新请求），留作兜底",
                t=self._t,
                请求号=request,
                text=said(transcript.text, 40),
            )
        return True

    def _take_carry(self, continuing: bool) -> bytes:
        """门又开了：是续上一句的话，把这句前面送过 ASR 的音频整段拿出来补进新请求。"""
        if not continuing or not self._sentence_audio:
            return b""
        seconds = len(self._sentence_audio) / (SAMPLE_RATE * SAMPLE_WIDTH)
        if seconds > CARRY_MAX_SECONDS:
            self._log.info(
                "续上的这句前面太长，不补音频，只把字拼起来",
                t=self._t,
                前文秒=round(seconds, 2),
                上限秒=CARRY_MAX_SECONDS,
            )
            self._sentence_audio = bytearray()
            self._carry_requests = []
            return b""
        replaced = set(self._carry_requests)
        self._superseded_requests.update(replaced)
        keep: list[tuple[str, int | None]] = []
        for text, request in zip(self._ptt_pending, self._ptt_pending_from):
            if request is not None and request in replaced:
                self._superseded_texts.append(text)
            else:
                keep.append((text, request))
        self._ptt_pending = [text for text, _ in keep]
        self._ptt_pending_from = [request for _, request in keep]
        self._utt_partial = ""
        self._log.info(
            "续上一句：前面的音频整段补进新请求，旧请求的结果不用",
            t=self._t,
            被替换的请求号=sorted(replaced),
            补进前文秒=round(seconds, 2),
        )
        return bytes(self._sentence_audio)

    def _is_dropped(self, transcript: Transcript) -> bool:
        request = getattr(transcript, "request", None)
        if request is None or request not in self._dropped_requests:
            return False
        self._log.info(
            "被丢弃那一句的识别结果，不当指令",
            t=self._t,
            定稿=transcript.definite,
            text=said(transcript.text, 40),
        )
        return True

    async def _discard_utterance(self, when: str, how: str) -> None:
        """这一句没说完就作废（2026-10-01，用户否决第八轮「挂断时说到一半照常派活」）。

        「没说完」= 门还开着（还没因停顿够久收尾）、按住说话 / 按住打断还按着、
        或者是被 App 强制松开的（切后台）。用户原话：「半句直接丢掉」——挂断时被截断的
        「删掉这个……」派给 agent，它只能猜着执行。

        不派活、不等定稿；ASR 请求不发结束包直接关掉（``AsrSession.abort_utterance``，
        压着没送出去的音频不送、不记账）；已经在路上的识别结果按请求号扔掉；
        「等尾巴时又开口」续上的前半句一起丢（同一句话）。
        """
        self._ptt_active = False
        self._ptt_started_at = None
        self._cancel_ptt_flush()
        heard = self._take_ptt_pending(self._utt_partial)
        self._utt_partial = ""
        self._heard_onset = None
        self._heard_call = None
        dropped_requests = list(self._sentence_requests)
        self._dropped_requests.update(self._sentence_requests)
        for request in dropped_requests:
            self._latency.forget(request)
        self._sentence_requests = []
        # 手机本机识别（2026-10-20）：告诉手机这一句作废了（字幕撤掉），之后再来的字不认。
        dropped_uid, self._client_open = self._client_open, None
        if dropped_uid is not None:
            await self._drop_client(dropped_uid, f"{when}{how}".rstrip("，,"))
        self._sentence_audio = bytearray()
        self._carry_requests = []
        self._pending_carry = b""
        tally, self._utt = self._utt, None
        opened, self._utt_opened = self._utt_opened, False
        opening = self._asr_opening
        if opened and opening is not None and not opening.drained:
            # 还在后台开 / 还没补送完：攒着的不送了（没送出去的不花钱）。
            opening.discarded = True
            opening.backlog.clear()
            if opening.request is not None:
                self._dropped_requests.add(opening.request)
        fields = tally.log_fields() if tally is not None else {}
        self._log.info(
            f"{when}这句没说完，丢弃：{heard or '（还没出字）'}",
            t=self._t,
            方式=how,
            已开识别请求=opened,
            丢弃的请求号=dropped_requests,
            **fields,
        )
        if opened and self._ptt_mode:
            # 和松手收尾一样挪到后台：读事件的循环不等它。下一次开请求之前会等它关干净。
            self._ptt_close = asyncio.create_task(
                self._abort_utterance(opening), name="ptt-abort"
            )

    async def _abort_utterance(self, opening: _AsrOpening | None = None) -> None:
        await self._await_opening(opening)
        async with self._asr_feeding:
            try:
                await self._asr.abort_utterance()
            except Exception:
                self._log.exception("取消 ASR 请求失败", t=self._t)

    async def _finish_utterance(self, how: str, *, hangover: float = 0.0) -> None:
        """一句话说完了（松手 / 门因停顿关了）：收掉这条 ASR 请求，等定稿。

        **一帧音频都没收到就不去收**——那条请求压根没开（见 `_utt_opened`），
        也就没有空的结束包要发。改成记一条响亮的 warning，再给 App 送一句
        人话：问题在手机的采集那头，不在识别。
        """
        tally, self._utt = self._utt, None
        opened, self._utt_opened = self._utt_opened, False
        if self._client_asr:
            # 手机本机识别（2026-10-20）：网关这头没有 ASR 请求要收，定稿随
            # transcript {final: true} 上来（_end_ptt 已经排好等它的兜底）。
            self._log.info(
                f"{self._closed_word}等手机送定稿（本机识别，不开火山）",
                t=self._t,
                方式=how,
                编号=self._client_open,
            )
            return
        if tally is not None and opened:
            self._latency.endpoint(tally.request, time.monotonic(), hangover=hangover)
        if tally is not None and (tally.empty or not opened):
            self._log.warning(
                "这一句一帧音频都没收到，App 那边没采到声音；没开 ASR 请求",
                t=self._t,
                方式=how,
                **tally.log_fields(),
            )
            await self._notify(NO_AUDIO_MESSAGE)
            return
        self._close_utterance_soon(tally, how, self._asr_opening)

    async def _notify(self, message: str) -> None:
        if self._on_notice is None:
            return
        try:
            await self._on_notice(localize(message, self.lang))
        except Exception:
            self._log.exception("on_notice 钩子失败")

    def _close_utterance_soon(
        self,
        tally: UtteranceTally | None = None,
        how: str = "",
        opening: _AsrOpening | None = None,
    ) -> None:
        """松手：把收 ASR 请求这件事挪到后台去做。

        **不能在读事件的循环里直接 await**：收尾要等服务端把最后一句定稿吐
        回来（最多 ``FINAL_RESULT_TIMEOUT``），堵在那儿的话这期间的入向事件
        一个都读不到 —— 包括用户下一次按下说话。
        """
        if not self._ptt_mode:
            return
        self._ptt_close = asyncio.create_task(
            self._close_utterance(tally, how, opening), name="ptt-close"
        )

    async def _close_utterance(
        self,
        tally: UtteranceTally | None = None,
        how: str = "",
        opening: _AsrOpening | None = None,
    ) -> None:
        await self._await_opening(opening)
        async with self._asr_feeding:
            try:
                await self._asr.end_utterance()
            except Exception:
                # 收不干净不该拖垮通话：下次按下会重新开一条。但必须留痕，
                # 否则表现就是"偶尔有一句没反应"，查无可查。
                self._log.exception("收 ASR 请求失败", t=self._t)
        if tally is not None:
            # 每条 ASR 请求收尾一行账：App 送了多少、火山吃了多少秒。
            # 和 App 那边「松开，本次发出 N 帧」对着看，断在哪一段一眼可见。
            self._log.info("这一句收尾", t=self._t, 方式=how, **tally.log_fields())
        # 一句刚说完，下一句多半紧跟着：先把下一条的手握好。
        self.prewarm_asr("一句刚收尾")

    def prewarm_asr(self, reason: str) -> None:
        """预计马上要开 ASR 请求：让 AsrSession 先握好一条备用连接（不花钱，见 asr）。

        手机本机识别时一条都不握（2026-10-20）：火山根本用不上。
        """
        if not self._ptt_mode or self._client_asr:
            return
        prewarm = getattr(self._asr, "prewarm", None)
        if callable(prewarm):
            try:
                prewarm(reason)
            except Exception:
                self._log.exception("预握 ASR 连接失败", t=self._t)

    def _set_asr_keep_warm(self, on: bool) -> None:
        if on and self._client_asr:
            # 手机本机识别：备用连接一直不握（2026-10-20）。
            on = False
        if self._ptt_mode and hasattr(self._asr, "keep_warm"):
            self._asr.keep_warm = on

    async def _await_utterance_close(self) -> None:
        task, self._ptt_close = self._ptt_close, None
        if task is None or task.done():
            return
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _ptt_tick(self) -> None:
        """按住说话模式下的节拍器。**它不再往 ASR 喂任何东西**。

        以前这里每 100ms 喂一片静音保活，那正是烧光配额的元凶（见
        :data:`PTT_TICK_MS`）。现在 ASR 请求跟着按住说话走，空闲时根本没有
        会话要保。

        留着它只为一件事：那道「按住超时」的闸得挂在一个**不靠客户端送任何
        东西就会自己响**的东西上。全场只有这一个这样的节拍器 —— 客户端彻底
        哑掉（连音频都不发了）时它照样到点。
        """
        pacer = _Pacer(interval=PTT_TICK_MS / 1000)
        pacer.start()
        try:
            while True:
                await pacer.wait()
                self._release_ptt_if_overdue()
        except asyncio.CancelledError:
            raise
        except Exception:
            # 节拍器挂了那道闸就没人管了，必须留下痕迹。
            self._log.exception("PTT 节拍器异常", t=self._t)

    async def _stop_ptt_ticker(self) -> None:
        task, self._ptt_ticker = self._ptt_ticker, None
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def _take_ptt_pending(self, tail: str = "") -> str:
        parts = [*self._ptt_pending, tail]
        self._ptt_pending = []
        self._ptt_pending_from = []
        text = "".join(part.strip() for part in parts if part.strip())
        fallback = "".join(p.strip() for p in self._superseded_texts if p.strip())
        self._superseded_texts = []
        if not text and fallback:
            # 前文补进了新请求，新请求却一个字都没回来（超时 / 断线）：别让这句白说。
            self._log.warning(
                "补进前文的新请求没出字，退回用被替换那几条请求的结果", t=self._t, text=said(fallback)
            )
            # 新请求的定稿要是之后才到，别再派一遍。
            self._dropped_requests.update(self._sentence_requests)
            return fallback
        return text

    def _end_ptt(self, *, delay: float | None = None) -> None:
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
            if delay is None:
                delay = self._ptt_endpoint_seconds + PTT_FLUSH_GRACE_SECONDS
                if self._client_asr:
                    # 手机本机识别：定稿已经到了就不用等；没到就等手机收尾送上来。
                    delay = 0.0 if self._client_sentence_final else CLIENT_FINAL_WAIT_SECONDS
            self._ptt_flush = asyncio.create_task(
                self._flush_ptt_after(delay),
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

    @property
    def _closed_word(self) -> str:
        """收尾日志的开头：持续通话里是门关了，不是松手（2026-10-05，免得排查时误当按住说话）。"""
        return "门关后" if self._call_active and not self._call_ptt else "松手后"

    async def _flush_ptt_after(self, delay: float) -> None:
        """松手后等尾巴定稿的兜底：等不到就用攒下的内容行动。"""
        await asyncio.sleep(delay)
        close = self._ptt_close
        if close is not None and not close.done():
            # 请求还在收尾（开得慢、积压刚补送完，服务端还在消化）：等它收完再下结论
            # （2026-10-03 第二轮）。定稿一到，_consume 会把这个任务取消掉直接行动。
            self._log.info(f"{self._closed_word}定稿还在路上，等这条请求收完", t=self._t)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(asyncio.shield(close), PTT_FLUSH_MAX_EXTRA_SECONDS)
        # 先摘掉引用再行动：行动期间再来的定稿不会 cancel 到正在念的回复。
        self._ptt_flush = None
        text = self._take_ptt_pending()
        if text:
            self._log.info(f"{self._closed_word}没等到尾巴定稿，用攒下的内容行动", t=self._t, text=said(text))
            await self._act_on_heard(text)
        else:
            self._log.info(f"{self._closed_word}没听到内容", t=self._t)
            await self._publish_call_state()

    # ── 手机本机识别（2026-10-20）──────────────────────

    @property
    def client_asr(self) -> bool:
        return self._client_asr

    async def _set_client_asr(self, client: bool) -> None:
        """``asr_mode``：这条连接的识别改在手机上做 / 改回火山。

        正在进行的那一句（门开着、按着、或者手机那边一句还没送定稿）一律丢掉：
        两种输入拼不成一句话。切回火山时通话里的备用连接照常握上。
        """
        if not self._ptt_mode:
            self._log.warning("这条会话不支持手机本机识别，忽略 asr_mode", t=self._t)
            return
        if client == self._client_asr:
            await self._ack_asr_mode()
            return
        if self._call_ptt:
            self._call_ptt = False
            if self._gate is not None:
                self._gate.force_close()
            await self._discard_utterance("切换识别方式时", "还按着按住打断")
        elif self._ptt_active:
            if self._gate is not None:
                self._gate.force_close()
            await self._discard_utterance("切换识别方式时", "这一句还没说完")
        if client:
            self._set_asr_keep_warm(False)
            self._client_asr = True
            # 手机不送音频了：接通中不再等「麦克风送来真声音」。
            self._uplink_ready = True
        else:
            self._client_asr = False
            self._client_open = None
            if not self._server_asr:
                # 手机本机识别用不了、退回火山，可火山也没配（2026-11-29）：说一声。
                await self._speech_unavailable()
            if self._call_active:
                # 手机这一刻起又开始送音频：门、VAD 从干净状态开始认。
                if self._gate is not None:
                    self._gate.reset()
                self._reset_call_vad("切回火山识别")
                self._set_asr_keep_warm(True)
                self.prewarm_asr("切回火山识别")
        self._log.info(
            "识别方式切换",
            t=self._t,
            识别="手机本机" if client else "火山",
            持续通话=self._call_active,
        )
        await self._ack_asr_mode()
        await self._publish_call_state()

    async def _speech_unavailable(self) -> None:
        """云端语音没配、这条连接又要用到它：交给 ``on_speech_unavailable``（2026-11-29）。"""
        if self._on_speech_unavailable is None:
            return
        try:
            await self._on_speech_unavailable()
        except Exception:
            self._log.exception("on_speech_unavailable 钩子失败")

    async def _ack_asr_mode(self) -> None:
        if self._on_asr_mode is None:
            return
        try:
            await self._on_asr_mode(self._client_asr)
        except Exception:
            self._log.exception("on_asr_mode 钩子失败")

    async def _drop_client(self, utterance_id: str, reason: str) -> None:
        """告诉手机这一句不认（``utterance_drop``）：字幕撤掉、之后的字别再送。"""
        request = self._client_utts.get(utterance_id)
        if request is not None:
            self._dropped_requests.add(request)
        else:
            # 没认过的编号也记一笔：之后再来它的字一律不认。
            self._client_utts[utterance_id] = request = self._new_client_request()
            self._dropped_requests.add(request)
        if self._on_utterance_drop is None:
            return
        try:
            await self._on_utterance_drop(utterance_id, reason)
        except Exception:
            self._log.exception("on_utterance_drop 钩子失败")

    def _new_client_request(self) -> int:
        self._client_next_request -= 1
        return self._client_next_request

    def _client_gate_closed_reason(self) -> str | None:
        """持续通话里，此刻许不许开始听一句（和音频那条路的门同一套规则）。"""
        if self._call_muted:
            return "静音中"
        hold = self._half_duplex_hold()
        if hold is not None:
            return f"agent 在说（{hold}）"
        if self._connecting():
            return "正在接通"
        agent = self._agent_state_now()
        if not voice_gate_open(agent, speaking=False):
            return "等你决定（只认按键）" if agent == AGENT_WAITING else "agent 在干活"
        return None

    async def _client_utterance_start(self, event: UtteranceStart) -> None:
        uid = event.utterance_id
        if not self._client_asr:
            self._log.warning("不在本机识别模式，utterance_start 不认", t=self._t, 编号=uid)
            await self._drop_client(uid, "网关没在本机识别模式")
            return
        if uid in self._client_utts:
            self._log.debug("重复的 utterance_start，忽略", t=self._t, 编号=uid)
            return
        held = event.ptt or not self._call_active or self._call_ptt
        if held:
            # 按住说话 / 按住打断：按钮就是门。只把编号绑到按着的这一句上。
            if not self._ptt_active:
                self._log.info("没按着，这句不认（本机识别）", t=self._t, 编号=uid)
                await self._drop_client(uid, "没按住")
                return
            request = self._new_client_request()
            self._client_utts[uid] = request
            self._register_request(request)
            self._client_open = uid
            self._client_sentence_final = False
            self._log.info("按住的这一句由手机识别", t=self._t, 编号=uid, 请求号=request)
            return
        reason = self._client_gate_closed_reason()
        if reason is not None:
            self._log.info(f"手机说有人声，但现在不听：{reason}，这句不认", t=self._t, 编号=uid)
            await self._drop_client(uid, reason)
            return
        if self._ptt_active:
            self._log.warning("上一句还没收尾又来一句，新的不认", t=self._t, 编号=uid, 上一句=self._client_open)
            await self._drop_client(uid, "上一句还没收尾")
            return
        now = time.monotonic()
        continuing = self._ptt_flush is not None and not self._ptt_flush.done()
        self._ptt_active = True
        self._ptt_started_at = now
        self._last_activity = now
        self._new_sentence()
        self._cancel_ptt_flush()
        self._call_utt_no += 1
        self._heard_onset = now
        self._heard_call = self._call_ended_event
        # 没有音频的账可记（手机不送音频）：别让丢弃 / 收尾的日志里冒出「全是 0」。
        self._utt = None
        self._utt_opened = False
        if self._call_stats is not None:
            self._call_stats.utterances += 1
        request = self._new_client_request()
        self._client_utts[uid] = request
        self._register_request(request)
        self._client_open = uid
        self._client_sentence_final = False
        self._log.info(
            "手机听到人声，开一句（本机识别，不开火山）",
            t=self._t,
            句号=self._call_utt_no,
            编号=uid,
            续上一句=continuing,
        )
        await self._publish_call_state()

    async def _client_transcript(self, event: ClientTranscript) -> None:
        uid = event.utterance_id
        text = event.text or ""
        request = self._client_utts.get(uid)
        if request is None:
            # 没有 utterance_start 的字（老客户端 / 帧丢了）：只有「此刻本来就在听」时才认，
            # 当作一句开始 + 结束。
            if not self._client_asr:
                self._log.warning("不在本机识别模式，transcript 不认", t=self._t, 编号=uid)
                await self._drop_client(uid, "网关没在本机识别模式")
                return
            await self._client_utterance_start(UtteranceStart(uid, ptt=False))
            request = self._client_utts.get(uid)
            if request is None or request in self._dropped_requests:
                return
        if request in self._dropped_requests:
            self._log.info(
                "被丢弃那一句的字（本机识别），不当指令",
                t=self._t,
                编号=uid,
                定稿=event.final,
                text=said(text, 40),
            )
            return
        self._last_activity = time.monotonic()
        if not event.final:
            if not self._utt_partial and text.strip():
                self._log.info("手机识别开始出字", t=self._t, 编号=uid, text=said(text, 40))
            self._utt_partial = text
            self._partial_count += 1
            return
        if self._client_open == uid:
            self._client_open = None
        self._client_sentence_final = True
        fields = self._latency.client(event.latency)
        if fields is not None:
            self._log.info("识别延迟", t=self._t, 编号=uid, **fields)
        if self._on_client_utterance is not None:
            try:
                self._on_client_utterance()
            except Exception:
                self._log.exception("on_client_utterance 钩子失败")
        # 只有标点（「.....」）和空的一样：什么都没听到，不派、不出声，直接回到「在听」。
        empty = not has_words(text)
        gate_sentence = self._call_active and not self._call_ptt and self._ptt_active
        if gate_sentence:
            # 持续通话里手机送来定稿 = 这句说完了（门关了）。
            self._log.info("手机说这句说完了，收尾", t=self._t, 句号=self._call_utt_no, 编号=uid)
            self._end_ptt(delay=0.0 if empty else CLIENT_FINAL_WAIT_SECONDS)
        elif empty and not self._ptt_active and self._ptt_flush is not None and not self._ptt_flush.done():
            # 松手之后手机说「什么都没听到」：不用干等兜底。
            self._cancel_ptt_flush()
            self._ptt_flush = asyncio.create_task(self._flush_ptt_after(0.0), name="ptt-flush")
        if empty:
            self._utt_partial = ""
        else:
            self._client_results.put_nowait(Transcript(text=text, definite=True, request=request))
        await self._publish_call_state()

    def _log_latency_summary(self, when: str) -> None:
        """一通电话挂断 / 一条连接结束：这段时间每条识别路的延迟 p50 / p90。"""
        for line in self._latency.summary():
            self._log.info("识别延迟汇总", t=self._t, 时机=when, **line)
        self._latency.samples.clear()
        # 播报首包（2026-10-21）：火山（网关）/ 手机·系统语音 / 手机·火山直连 各一行。
        for line in self._speech_latency.summary():
            self._log.info("播报延迟汇总", t=self._t, 时机=when, **line)
        self._speech_latency.reset()

    # ── 持续通话（2026-09-28）──────────────────────────

    @property
    def call_active(self) -> bool:
        return self._call_active

    def _half_duplex_hold(self) -> str | None:
        """半双工此刻为什么关着门（``None`` = 半双工不管，交给别的条件）。

        **这是门的最高优先级**（2026-09-29）：只要有一条理由成立，门就关着，任何
        「放开」都只是撤掉自己那一条理由，不能越过别的理由把门打开。

        1. 正在合成或推送（拿着播放锁 / 播放器在推帧）——含 TTS 首包还没来的那几秒；
        2. 有汇报被认领了、还没念完（:meth:`claim_report`）——含等播放锁的那一小会儿；
        3. 手机还在播：推过去的音频按实时算还没播完（``Player.playout_ends_at``）；
        4. 回声保护期：上面这些都结束之后再多关 ``call_unmute_guard_ms``；
        5. 马上要念一条汇报、还没被认领（:meth:`expect_report`，5 秒兜底）。
        """
        if self._speaking.locked() or self._playing_now():
            return HOLD_SAYING
        if self._claimed_reports:
            return HOLD_CLAIMED
        now = time.monotonic()
        playout = self.player.playout_ends_at
        if now < playout:
            return HOLD_PLAYOUT
        if self._last_say_end is not None or playout > 0:
            ended = max(self._last_say_end or 0.0, playout)
            if now - ended < self._call_unmute_guard:
                return HOLD_GUARD
        if self._expecting_report():
            return HOLD_EXPECTING
        return None

    def _agent_speaking(self) -> bool:
        """半双工的「闭嘴」判据，见 :meth:`_half_duplex_hold`。"""
        return self._half_duplex_hold() is not None

    def _hold_ends_at(self) -> float | None:
        """按时间结束的那几种理由（手机在播、保护期）什么时候到头。"""
        playout = self.player.playout_ends_at
        if self._last_say_end is None and playout <= 0:
            return None
        return max(self._last_say_end or 0.0, playout) + self._call_unmute_guard

    def _schedule_hold_recheck(self) -> None:
        """半双工按时间放开的那一刻没有别的事件，状态栏得有人补一帧。"""
        at = self._hold_ends_at()
        if at is None or at <= time.monotonic():
            return
        if (
            self._hold_recheck is not None
            and not self._hold_recheck.done()
            and self._hold_recheck_at >= at
        ):
            return
        if self._hold_recheck is not None and not self._hold_recheck.done():
            self._hold_recheck.cancel()
        self._hold_recheck_at = at
        self._hold_recheck = asyncio.create_task(
            self._recheck_hold_at(at), name="hold-recheck"
        )
        self._call_tasks = [t for t in self._call_tasks if not t.done()]
        self._call_tasks.append(self._hold_recheck)

    async def _recheck_hold_at(self, at: float) -> None:
        # 睡醒了再对一次表：Windows 的事件循环按时钟精度（约 16 毫秒）可以提前唤醒，那一刻
        # ``at`` 还没到，发出去的状态仍是「在说」，之后再没有人补这一帧（2026-12-09）。
        while True:
            await asyncio.sleep(max(0.0, at - time.monotonic()) + 0.005)
            if time.monotonic() >= at:
                break
        await self._publish_call_state()

    def _phase(self) -> str:
        hold = self._half_duplex_hold()
        if hold in (HOLD_SAYING, HOLD_CLAIMED, HOLD_PLAYOUT, HOLD_GUARD) and not (
            self._call_ptt and hold != HOLD_SAYING
        ):
            # 念着、准备念、手机还在播、刚念完的回声保护期：都是「agent 在说」，
            # 门都关着——状态栏不许写「在听你说」（2026-09-29 真机：首包慢了
            # 10 秒，网关一口气推完就报了「在听」，手机上汇报才开始响）。
            return PHASE_SPEAKING
        if self._connecting() and not self._call_ptt:
            # 通话刚建起来：问候语还没开念、或者手机麦克风还只送全 0（2026-09-30）。
            return PHASE_CONNECTING
        if self._acting or (self._ptt_flush is not None and not self._ptt_flush.done()):
            return PHASE_THINKING
        if self._ptt_active:
            # 正按着「按住打断」说话，或者门开着在收一句：那就是在听。
            return PHASE_LISTENING
        agent = self._agent_state_now()
        if not voice_gate_open(agent, speaking=False):
            return PHASE_WAITING if agent == AGENT_WAITING else PHASE_WORKING
        if self._expecting_report():
            # 活干完了、汇报马上念：不闪「在听你说」（2026-09-29）。
            return PHASE_THINKING
        return PHASE_LISTENING

    async def refresh_call_state(self) -> None:
        """通话状态没变也再发一帧（按了 5 开关自动批准之后，状态栏那个小标记要跟上）。"""
        if self._call_active:
            await self._publish_call_state(force=True)

    async def _publish_call_state(self, *, force: bool = False) -> None:
        """告诉 App 通话状态变了（状态栏：在听你说 / 在想 / agent 在说）。

        只在变化时发（``force`` 除外）；不在通话里时只发一次「结束了」，之后不再刷。
        """
        if self._on_call_state is None:
            return
        # **先排补发的定时器、再算相位**（2026-10-03）：反过来的话，算相位时手机还差几
        # 微秒播完（判 speaking），排定时器时已经播完（不排）——状态栏就一直停在「agent
        # 在说」，再没人补一帧。本机 test_progress_repeat 偶发失败就是它。
        if self._call_active:
            self._schedule_hold_recheck()
        state = (self._call_active, self._phase() if self._call_active else PHASE_LISTENING)
        if state == self._published_state and not force and not self._call_state_unsent:
            return
        if not self._call_active and self._published_state is None:
            return
        self._published_state = state
        # **一帧一帧按顺序发**（2026-12-29）：钩子发帧之前要先问一次 task-server，两个
        # 任务前后脚各发一帧时，后一帧会超到前面去——「在听」先到、「在想」后到，手机就
        # 一直停在「在想」，而网关以为早就报过「在听」了，再也不补。
        # 排队时又变了的那一帧不用发，新的那帧跟在后面。
        try:
            async with self._call_state_lock:
                if state != self._published_state:
                    return
                self._call_state_unsent = False
                await self._on_call_state(*state)
        except asyncio.CancelledError:
            # 这一帧可能没发出去：下一次别因为「状态没变」跳过。
            self._call_state_unsent = True
            raise
        except Exception:
            self._log.exception("on_call_state 钩子失败")

    async def _start_call(self, *, greet: bool) -> None:
        if not self._ptt_mode or self._call_vad_factory is None:
            self._log.warning("这条会话不支持持续通话，忽略 call_start", t=self._t)
            return
        if self._call_active:
            self._log.info("已经在持续通话里了", t=self._t)
            await self._publish_call_state()
            return
        if self._ptt_active:
            # 正按着说话时切进通话：当作松手，已经说的那段照常处理。
            self._log.info("按住说话中切进通话，当作松手", t=self._t)
            self._end_ptt()
            await self._finish_utterance("按住说话中切进通话")
        if self._call_vad is None:
            self._call_vad = self._call_vad_factory()
        else:
            self._call_vad.reset()
            self._log.info("VAD 重置", t=self._t, 原因="新的一通电话")
        self._zero_run = 0
        self._zero_run_logged = False
        self._call_utt_no = 0
        self._gate = SpeechGate(
            preroll_ms=self._call_preroll_ms, hangover_ms=self._call_hangover_ms
        )
        self._call_active = True
        self._call_muted = False
        self._muted_dropped = 0
        self._unmuted_at = None
        self._call_stats = CallUplinkStats()
        self._last_activity = time.monotonic()
        # 正在接通（2026-09-30）：手机麦克风送来真声音、问候语念完之前门关着，
        # 状态栏写「正在接通…」——以前这一刻直接发 listening，接着问候语一开念
        # 又变 speaking，用户看到的是「在听你说」闪一下。
        # 手机本机识别时手机根本不送音频，「麦克风送来真声音」这一条等不到也不用等：
        # 手机只在网关说「在听」时才识别，接通中那几秒的全 0 喂不进任何东西。
        self._uplink_ready = self._uplink_ready_frames == 0 or self._client_asr
        self._uplink_real_run = 0
        # 这一通电话的「挂断了」信号（2026-09-30 问题 2）。
        self._call_ended_event = asyncio.Event()
        self._greeting_pending = bool(greet and self._call_greeting)
        self._log.info(
            "进入持续通话", t=self._t, 应一声=greet, 识别="手机本机" if self._client_asr else "火山"
        )
        if not self._client_asr and not self._server_asr:
            self._log.info("云端识别没配，这通电话网关这边听不了（VAD 不跑）", t=self._t)
            await self._speech_unavailable()
        # 通话里随时会开口：备用 ASR 连接一直握着（只握手、不送音频，见 asr.SPARE_MAX_AGE）。
        self._set_asr_keep_warm(True)
        self.prewarm_asr("通话开始")
        self._call_tasks.append(
            asyncio.create_task(self._check_call_uplink(), name="call-uplink-check")
        )
        self._call_tasks.append(
            asyncio.create_task(self._connecting_deadline(), name="call-connecting")
        )
        await self._publish_call_state()
        if self._greeting_pending:
            self._call_tasks.append(
                asyncio.create_task(self._say_call_greeting(), name="call-greeting")
            )
        if self._on_call_started is not None:
            # 挂断时没念完的汇报：重拨进来就接着念（分发器被戳醒，见 announcer）。
            try:
                self._on_call_started()
            except Exception:
                self._log.exception("on_call_started 钩子失败")

    def _connecting(self) -> bool:
        """通话还在「接通中」：麦克风没送来真声音，或者问候语还没开念。"""
        return self._call_active and (not self._uplink_ready or self._greeting_pending)

    async def _say_call_greeting(self) -> None:
        try:
            await self.say(self._call_greeting)
        finally:
            self._greeting_pending = False
            await self._publish_call_state()

    async def _mark_uplink_ready(self, why: str, *, warn: bool = False) -> None:
        if self._uplink_ready:
            return
        self._uplink_ready = True
        if not warn:
            # 麦克风真接上了：VAD 从干净状态开始认人声（之前喂过的只有系统电话切换
            # 那一两秒的杂音，别让它拖累第一句）。
            self._reset_call_vad("麦克风真接上了（接通中第一次连着收到真声音）")
        if warn:
            self._log.warning(f"不再显示接通中：{why}", t=self._t)
        else:
            self._log.info(f"上行接通了：{why}", t=self._t)
        await self._publish_call_state()

    async def _connecting_deadline(self) -> None:
        await asyncio.sleep(CONNECTING_MAX_SECONDS)
        if self._call_active and not self._uplink_ready:
            if self._call_muted:
                # 静音着（2026-10-13）：没音频是用户自己要的，不是采集坏了。
                await self._mark_uplink_ready("静音中，不再等手机的麦克风")
                return
            await self._mark_uplink_ready(
                f"{CONNECTING_MAX_SECONDS:g} 秒了手机的麦克风还没送来真声音", warn=True
            )

    async def _stop_call(self, reason: str, *, when: str = "挂断时") -> None:
        if not self._call_active:
            return
        # 挂断即撤回（2026-09-30 问题 2）：正在念的当场停（App 那边缓冲的随 say_abort
        # 清掉），排着队、属于这通电话的不念了。以前挂断之后网关照样把这句推完，
        # App 在普通播放里接着响；用户紧跟着重拨，这半句被带进了新通话，和新通话的
        # 「在呢，你说」叠在一起，通话专用播放引擎随后整段哑掉。
        if self._call_ended_event is not None:
            self._call_ended_event.set()
        if self._current_say_cut is not None:
            self._current_say_cut.set()
        gate, self._gate = self._gate, None
        # 挂断那一刻这句说完没有（2026-10-01，用户否决第八轮的「说到一半照常派活」）：
        # - 门已经因为停顿够久关上了（这句交给 ASR 收尾、定稿在路上）= 说完了，照常
        #   派活（回话不念，见 _act_on_heard）；
        # - 门还开着 / 还按着「按住打断」= 没说完，整句丢掉，不派、不等定稿。
        if self._call_ptt:
            self._call_ptt = False
            if gate is not None:
                gate.force_close()
            await self._discard_utterance(when, "还按着按住打断")
        elif gate is not None and gate.force_close() and self._ptt_active:
            await self._discard_utterance(when, "门还开着，没停顿够")
        elif self._client_asr and self._ptt_active:
            await self._discard_utterance(when, "这一句还没说完（本机识别）")
        self._call_active = False
        self._call_muted = False
        self._muted_dropped = 0
        self._unmuted_at = None
        self._uplink_ready = True
        self._greeting_pending = False
        self._expected_reports.clear()
        self._set_asr_keep_warm(False)
        # 不清 _heard_onset / _heard_call：挂断前已经说完、定稿还在路上的那句还要派出去，
        # 派之前照样过回声兜底（真机 05:38:56：挂断那一刻门里录的是 agent 念的
        # 「汇报完毕。」，没过兜底就被派成了一条指令）。没说完被丢弃的那句已经清掉了。
        stats, self._call_stats = self._call_stats, None
        self._log_latency_summary("挂断")
        fields = stats.log_fields() if stats is not None else {}
        if self._client_asr:
            # 手机本机识别：本来就不送音频，「一帧都没收到」不是毛病（2026-10-20）。
            self._log.info(
                "退出持续通话",
                t=self._t,
                原因=reason,
                识别="手机本机",
                句数=stats.utterances if stats is not None else 0,
            )
        elif stats is not None and stats.frames_in == 0:
            self._log.warning("退出持续通话", t=self._t, 原因=reason, **fields)
        else:
            self._log.info("退出持续通话", t=self._t, 原因=reason, **fields)
        await self._publish_call_state()

    async def _set_call_muted(self, muted: bool) -> None:
        """通话里临时静音 / 恢复（2026-10-13，``mute`` 帧；2026-10-15 第二轮）。

        **状态只在静音那一刻清，取消静音时不再清第二遍**（2026-10-15）：

        - 静音：门还开着 = 这句没说完，走和挂断同一条丢弃路（``_discard_utterance``），
          不派、不等定稿、ASR 请求直接取消；还按着「按住打断」也一样丢（App 那边会先
          发 ``talk_end {reason: forced}``，这里兜老 App / 帧序）。已经因停顿收尾、定稿
          在路上的那句是说完了的，照常派。然后门回到刚建好的样子（预录环清空）、VAD
          重置、全 0 计数清零——静音前的音频不许在恢复后被补进下一句。
        - 静音期间进来的帧一律扔在 VAD 和门之前（``_call_audio``），所以取消静音时门、
          预录环、VAD 都还是静音那一刻清好的干净状态，**不用再清**：取消静音后紧跟着的
          第一帧直接进 VAD、进预录环，第一个字不会因为又一次重置被吃掉。
        - 取消静音时顺手让 ASR 备用连接握好（静音期间可能被「放久了」扔掉、或者被丢弃的
          那句用掉了），开口第一句不用现握手；5 秒上行体检从这一刻起重新数。
        """
        if not self._call_active:
            self._log.info("不在持续通话里，忽略 mute", t=self._t, 静音=muted)
            return
        if muted == self._call_muted:
            self._log.debug("静音状态没变", t=self._t, 静音=muted)
            return
        self._call_muted = muted
        gate = self._gate
        if muted:
            self._log.info("通话静音", t=self._t, 按着按住打断=self._call_ptt)
            if self._call_ptt:
                self._call_ptt = False
                if gate is not None:
                    gate.force_close()
                await self._discard_utterance("静音时", "还按着按住打断")
            elif gate is not None and gate.force_close() and self._ptt_active:
                await self._discard_utterance("静音时", "门还开着，没停顿够")
            elif self._client_asr and self._ptt_active:
                await self._discard_utterance("静音时", "这一句还没说完（本机识别）")
            # 上一句说完了、定稿还在路上：它照常派，但它的音频不许在恢复之后被当成
            # 「续上一句」的前文补进新请求。
            self._sentence_audio = bytearray()
            self._carry_requests = []
            self._pending_carry = b""
            if gate is not None:
                gate.reset()
            self._zero_run = 0
            self._zero_run_logged = False
            self._reset_call_vad("静音")
        else:
            self._unmuted_at = time.monotonic()
            self._log.info(
                "通话取消静音（门和 VAD 静音时已清好，不再重置）",
                t=self._t,
                静音期间扔掉的帧=self._muted_dropped,
            )
            self._muted_dropped = 0
            self.prewarm_asr("取消静音")
            stats = self._call_stats
            if stats is not None and not stats.checked:
                self._call_tasks.append(
                    asyncio.create_task(self._check_call_uplink(), name="call-uplink-check")
                )
        await self._publish_call_state()

    def _reset_call_vad(self, reason: str) -> None:
        """VAD 从干净状态开始。**一句话进行中（门开着 / 按着按住打断）不重置**（2026-10-03）。"""
        vad, gate = self._call_vad, self._gate
        if vad is None:
            return
        if (gate is not None and gate.is_open) or self._call_ptt:
            self._log.info(
                "VAD 不重置：一句话正在进行", t=self._t, 原因=reason, 句号=self._call_utt_no
            )
            return
        vad.reset()
        self._log.info("VAD 重置", t=self._t, 原因=reason)

    def _open_utterance_no(self) -> int | None:
        gate = self._gate
        return self._call_utt_no if gate is not None and gate.is_open else None

    def _note_zero_run(self, zero: bool) -> None:
        """上行全 0 段的开始 / 结束各打一行；采集真的断了很久之后恢复，VAD 重置。"""
        if zero:
            self._zero_run += 1
            if self._zero_run == ZERO_RUN_LOG_FRAMES:
                self._zero_run_logged = True
                self._log.info(
                    "上行开始全 0（数字静音）",
                    t=self._t,
                    已连续毫秒=ZERO_RUN_LOG_FRAMES * FRAME_MS,
                    句号=self._open_utterance_no(),
                    请求号=self._utt.request if self._utt is not None else None,
                )
            return
        run, self._zero_run = self._zero_run, 0
        if run == 0:
            return
        if self._zero_run_logged:
            self._zero_run_logged = False
            self._log.info(
                "上行全 0 结束，真声音回来了",
                t=self._t,
                持续秒=round(run * FRAME_MS / 1000, 2),
                句号=self._open_utterance_no(),
                请求号=self._utt.request if self._utt is not None else None,
            )
        # 接通中那一段由「麦克风真接上了」那一下重置（_mark_uplink_ready），这里不重复。
        if run >= CAPTURE_GAP_RESET_FRAMES and self._uplink_ready:
            self._reset_call_vad(f"采集断了 {run * FRAME_MS / 1000:.1f} 秒（全 0）之后恢复")

    async def _call_audio(self, pcm: bytes) -> None:
        """持续通话里的一帧：过 VAD，过门，门说送才送。"""
        vad, gate = self._call_vad, self._gate
        if vad is None or gate is None:
            return
        if self._call_muted:
            # 静音中（2026-10-13）：App 本来就不送；漏进来的也不喂 VAD、不过门、不记账。
            self._muted_dropped += 1
            return
        # 数字静音（全 0）不喂 VAD（2026-09-30）：iPhone 上每通电话开头兜底采集都先送
        # 1.5~2 秒全 0，喂进 silero 之后它对紧跟着的真人声打分明显偏低（本机实测同一段
        # 人声：直接喂 0.96 分、第 15 帧认出；前面垫 1.5 秒全 0 之后 0.43~0.81 分、晚
        # 60~220ms 才认出，有一次整句没认出来）——开口第一句就这么被吞了。全 0 帧里
        # 本来就没有声音，对门来说就是「不是人声」。
        digital_silence = pcm_peak(pcm) <= DIGITAL_SILENCE_PEAK
        self._note_zero_run(digital_silence)
        # 云端识别没配（2026-11-29）：VAD 不跑——门永远不会因为人声打开，喂了也是白算。
        if not digital_silence and self._server_asr:
            for _ in vad.feed(pcm):
                pass
        if self._call_stats is not None:
            self._call_stats.note_in(pcm, getattr(vad, "last_probability", None))
        if not self._uplink_ready:
            # 接通中：等手机的麦克风送来连续几帧真声音（不是全 0）。
            if not digital_silence:
                self._uplink_real_run += 1
            else:
                self._uplink_real_run = 0
            if self._uplink_real_run >= self._uplink_ready_frames:
                await self._mark_uplink_ready("手机的麦克风送来真声音了")
        if self._call_ptt:
            await self._call_ptt_audio(pcm)
            return
        if gate.is_open and not self._ptt_active:
            # 按住超时的闸（MAX_PTT_SECONDS）替它松了手：门也得跟着关，
            # 并且要先等到一段安静才许再开，不然一直有人声（电视）就一直烧。
            self._log.warning(
                "持续通话里一句话太长，强制收尾",
                t=self._t,
                句号=self._call_utt_no,
                请求号=self._utt.request if self._utt is not None else None,
            )
            gate.force_close()
            await self._finish_utterance("持续通话·超时强制收尾")
            await self._publish_call_state()
            return
        # 门的规则表（gate.voice_gate_open）：agent 在说、或者任务在跑，门都关着。
        # 接通中（问候语没念完、麦克风还没真声音）门也关着（2026-09-30）。
        muted = self._connecting() or not voice_gate_open(
            self._agent_state_now(), speaking=self._agent_speaking()
        )
        voiced = vad.is_speaking and not digital_silence
        for step in gate.feed(pcm, voiced=voiced, muted=muted):
            if step.action is GateAction.OPEN:
                now = time.monotonic()
                # 上一句还在等尾巴定稿时又开口：当作同一句话的续。
                continuing = self._ptt_flush is not None and not self._ptt_flush.done()
                self._ptt_active = True
                self._ptt_started_at = now
                self._last_activity = now
                self._new_sentence()
                self._cancel_ptt_flush()
                self._call_utt_no += 1
                self._pending_carry = self._take_carry(continuing)
                self._log.info(
                    "听到人声，开一条识别请求",
                    t=self._t,
                    句号=self._call_utt_no,
                    续上一句=continuing,
                    VAD分=round(float(getattr(vad, "last_probability", 0.0) or 0.0), 2),
                )
                self._heard_onset = now
                self._heard_call = self._call_ended_event
                self._utt = UtteranceTally(utterance=self._call_utt_no)
                self._utt_opened = True
                if self._call_stats is not None:
                    self._call_stats.utterances += 1
                # 不等请求开好（2026-10-03 第二轮）：后面的帧照常过门，要送的先攒着。
                await self._begin_utterance()
                await self._publish_call_state()
            elif step.action is GateAction.FEED:
                if voiced:
                    self._voiced_since_final = True
                if self._utt is not None:
                    self._utt.note_in(step.pcm)
                self._captured.extend(step.pcm)
                carry, self._pending_carry = self._pending_carry, b""
                if carry and self._utt is not None:
                    self._utt.carried_bytes += len(carry)
                self._sentence_audio.extend(step.pcm)
                await self._feed_asr(carry + step.pcm if carry else step.pcm)
            elif step.action is GateAction.CLOSE:
                if self._ptt_active:
                    fields = {
                        "t": self._t,
                        "句号": self._call_utt_no,
                        "请求号": self._utt.request if self._utt is not None else None,
                    }
                    if step.reason == CLOSE_HANGOVER:
                        self._log.info("停顿够久了，收掉这条识别请求", **fields)
                    else:
                        self._log.info(
                            "门被规则关上，收掉这条识别请求", 原因=step.reason, **fields
                        )
                    # 定稿在门还开着时就到齐了（2026-12-22）：门的停顿（1500ms）比火山的
                    # end_window（800ms）长，这是常态。那之后门里没再过人声、火山也没再
                    # 出字，尾巴上不会再有定稿——别干等那道兜底（1.9 秒），这条请求一收完
                    # 就行动。
                    settled = (
                        step.reason == CLOSE_HANGOVER
                        and bool(self._ptt_pending)
                        and not self._voiced_since_final
                        and not self._utt_partial.strip()
                    )
                    self._end_ptt(delay=0.0 if settled else None)
                    await self._finish_utterance(
                        "持续通话",
                        hangover=self._call_hangover_ms / 1000
                        if step.reason == CLOSE_HANGOVER
                        else 0.0,
                    )
                await self._publish_call_state()
        if digital_silence and gate.is_open and self._utt is not None:
            self._utt.zero_frames += 1

    async def _call_ptt_audio(self, pcm: bytes) -> None:
        """持续通话里按着「按住打断」：绕过门，像按住说话一样直送。"""
        if not self._ptt_active:
            # 按住超时的闸（MAX_PTT_SECONDS）替他松了手。
            self._log.warning("持续通话里按住打断太久，当作松开", t=self._t)
            await self._release_call_ptt("按住打断·超时")
            return
        if self._utt is not None:
            self._utt.note_in(pcm)
            if not self._utt_opened:
                self._utt_opened = True
                if self._call_stats is not None:
                    self._call_stats.utterances += 1
                await self._begin_utterance()
        self._captured.extend(pcm)
        await self._feed_asr(pcm)

    async def _check_call_uplink(self) -> None:
        """进入持续通话 N 秒后做一次上行体检，打一行账。

        一帧都没收到、或者收到的全是数字静音，就是「说什么都没反应」的
        根因，必须响亮地说出来（warning + 给 App 一句人话），而不是让用户
        对着电话干说二十秒、日志里一个字都没有——2026-09-28 真机上就是这样。
        """
        await asyncio.sleep(CALL_UPLINK_CHECK_SECONDS)
        stats = self._call_stats
        if not self._call_active or stats is None or stats.checked:
            return
        if self._client_asr:
            # 手机本机识别（2026-10-20）：手机本来就不送音频，体检在手机那头做（App 自己
            # 那个 5 秒体检看的是采集，不是上行）。
            stats.checked = True
            self._log.info("持续通话上行体检：手机本机识别，不送音频，不判", t=self._t)
            return
        if self._call_muted:
            # 静音着（2026-10-13；2026-10-15 起不管收没收到帧都不判）：没音频是用户自己
            # 按的静音，iOS 还会把静音中的输入压成全 0。取消静音时从那一刻起再数一次。
            self._log.info("持续通话上行体检：静音中，推迟到取消静音之后", t=self._t)
            return
        unmuted_at = self._unmuted_at
        if (
            unmuted_at is not None
            and time.monotonic() - unmuted_at < CALL_UPLINK_CHECK_SECONDS * 0.9
        ):
            # 刚取消静音不到 N 秒（这是静音前排下的那一次）：取消静音时排的那一次会判。
            return
        stats.checked = True
        verdict = stats.verdict()
        fields = stats.log_fields()
        if stats.frames_in == 0:
            self._log.warning("持续通话上行体检：一帧音频都没收到", t=self._t, **fields)
            await self._notify(t("no_mic_audio", LANG_ZH))
        elif verdict.startswith("收到了音频但全是数字静音"):
            self._log.warning("持续通话上行体检：收到的全是静音", t=self._t, **fields)
            # 2026-09-28 真机：挂断后几秒再拨，手机的采集会话在跑、块照送，
            # 内容全是 0——占着麦克风的是刚刚那通系统电话在切换，不是「别的
            # 程序」。以前这句写「像是被别的东西占着」，用户以为有别的 App 在录音。
            # App 那头 1.5 秒全 0 就自己重起采集，这里只说清楚在发生什么。
            await self._notify(CALL_UPLINK_SILENT_NOTICE)
        else:
            self._log.info("持续通话上行体检", t=self._t, **fields)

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
