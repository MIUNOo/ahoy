# SPDX-License-Identifier: AGPL-3.0-only
"""传输层抽象：一路通话的音频与控制信令从哪来、到哪去。

CallSession 只面对这个接口，不关心对端是 Asterisk 的 AudioSocket
（SIP/Zoiper 路径）还是原生 App 的 WebSocket。入向收敛成两类事件：

- :class:`AudioIn` —— 一段入向 PCM。
- :class:`DtmfIn` —— 一次按键。SIP 路径的 DTMF 和 App 的热键按钮走同一种
  事件，session 不必区分按键是从电话键盘还是屏幕按钮来的。
- :class:`TalkStart` / :class:`TalkEnd` —— App 的「按住说话」按钮。SIP 路径
  永远不发这两个：那边靠 VAD 猜用户有没有开口，而按钮是物理事件，按下就是
  打断、松开就是端点，没有误判。只有 WebSocket 传输层会产生它们。
- :class:`CallStart` / :class:`CallEnd` —— App 的「通话派活」进出持续通话
  （2026-09-28）。同一条连接在按住说话和持续通话之间切换，只有 WS 会产生。
- :class:`AsrMode` / :class:`UtteranceStart` / :class:`ClientTranscript` —— 手机
  本机识别（2026-10-20）：手机不送音频、改送识别好的字，网关的状态机照旧决定
  「这一刻许不许听」。只有 WS 会产生。
- :class:`TtsMode` / :class:`SayAck` —— 手机本机播报（2026-10-21）：网关不合成、只送
  ``say`` 帧，手机合成、播放，用 ``say_ack`` 报开念 / 念完 / 停了。只有 WS 会产生。

传输层自己的杂音（协议错误帧之类）由各实现就地记日志消化，不进事件流——
session 对它们无事可做，转发出来只是逼每个消费者写一个忽略分支。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class AudioIn:
    """一段入向音频，裸 PCM。"""

    pcm: bytes


@dataclass(frozen=True, slots=True)
class DtmfIn:
    """一次按键，digit 为单个字符（0-9、*、#）。"""

    digit: str


@dataclass(frozen=True, slots=True)
class TalkStart:
    """「按住说话」按钮按下。

    语义有两层，session 都要照做：立刻掐掉正在播的语音（不看 barge-in 开关，
    按钮不是 VAD，没有回声误判的问题），并开始把随后的入向音频当作一次发言。
    """


@dataclass(frozen=True, slots=True)
class TalkEnd:
    """「按住说话」按钮松开。

    这一刻就是权威端点。SIP 路径要等 800ms 静音、还会被手机静音抑制骗到，
    这里全都不存在——松手即定稿。

    ``discard``（2026-10-01）：不是用户自己松的手，是 App 替他松的（切后台 /
    上滑退出时强制松开，``talk_end {reason: "forced"}``）。没松手 = 没说完，
    这一句丢掉、不派活——半句话派出去 agent 只能猜着执行。
    """

    discard: bool = False


@dataclass(frozen=True, slots=True)
class TalkInterrupt:
    """「按住打断」按下（2026-09-28）：agent 在干活时按住说话。

    三件事，按顺序：停掉当前任务（task-server ``POST /sessions/{id}/cancel``，
    runner 用 ``interrupt()`` 让模型停在当前这一步）→ 停掉正在播的 TTS →
    像按住说话一样开一条 ASR 请求。松开照旧是 :class:`TalkEnd`。

    持续通话里也认（和 :class:`TalkStart` 不同）：agent 在干活时语音门是关着
    的，这是通话里唯一能插话的路。没有任务在跑时 App 发的是 ``talk_start``；
    真收到了这一帧、而 agent 其实闲着，就只当按住说话，不发取消。
    """


@dataclass(frozen=True, slots=True)
class CallStart:
    """App 进入「持续通话」（2026-09-28）。

    之后这条连接上的音频**一直**在来，由 session 里的 VAD 门决定哪几段送给
    ASR（见 :mod:`voice_gateway.gate`）。``greet``：要不要先应一声——主动
    拨过来的要，接听回拨转过来的不要（刚念完汇报，再来一句「在呢」是废话）。
    """

    greet: bool = True


@dataclass(frozen=True, slots=True)
class CallEnd:
    """App 挂断持续通话，回到「按住说话」。连接不断。"""


@dataclass(frozen=True, slots=True)
class Mute:
    """持续通话里的临时静音开关（2026-10-13，``mute {muted}``）。

    静音期间 App 根本不送麦克风音频（零 ASR 花费）；这一帧是告诉网关：
    静音那一刻门还开着的那半句**丢掉**（同挂断时没说完的那句），VAD 和预录缓冲
    清空——恢复之后的第一句不许带上静音之前的音频。只在静音时清，取消静音时不再
    清第二遍（第一个字不被吃掉，2026-10-15）。静音期间按住打断不认（App 上按不动；
    静音那一刻还按着的那句丢掉）。
    """

    muted: bool


@dataclass(frozen=True, slots=True)
class AsrMode:
    """这条连接的识别在哪做（2026-10-20，``asr_mode {mode}``）。

    ``client=True``：手机本机识别（iOS 26 的 SpeechAnalyzer），手机**不再送音频**，
    改送 :class:`UtteranceStart` / :class:`ClientTranscript`；网关一条火山 ASR 连接都
    不开（含备用连接）。``False``：回到老样子——手机送音频，网关的门 + 火山识别。
    手机本机识别出错时 App 发它切回来（自动退回火山）。
    """

    client: bool


@dataclass(frozen=True, slots=True)
class UtteranceStart:
    """手机本机识别：一句话开始了（2026-10-20，``utterance_start``）。

    持续通话里 = 「门开了」的请求：网关按自己的状态机（半双工、接通中、agent 在
    干活 / 等你、静音）判这一刻许不许听，不许就回 ``utterance_drop``，这句的字一律
    不认。按住说话 / 按住打断里（``ptt=True``）它紧跟在 ``talk_start`` /
    ``talk_interrupt`` 后面，只是把这句的编号绑到按着的这一句上。
    """

    utterance_id: str
    ptt: bool = False


@dataclass(frozen=True, slots=True)
class ClientTranscript:
    """手机本机识别出的字（2026-10-20，``transcript {utterance_id, text, final}``）。

    ``final=False`` 是中间结果（只记日志 / 首字延迟）；``final=True`` 是这一句的
    定稿，也是这一句的结束（持续通话里 = 门关了、按住说话里 = 松手后的尾巴）。
    ``latency`` 是手机自己量的延迟（毫秒），网关照抄进 ``识别延迟`` 那张表。
    """

    utterance_id: str
    text: str
    final: bool
    latency: dict | None = None


@dataclass(frozen=True, slots=True)
class TtsMode:
    """这条连接的播报在哪合成（2026-10-21，``tts_mode {mode}``）。

    ``client=True``：手机本机播报——网关**不调火山 TTS、不推下行音频**，每句话发一帧
    ``say {speech_id, text, …}``，手机自己合成、播放；``False``：回到老样子（火山合成、
    网关推 PCM）。手机那头合成坏了 / 设置改成「火山（Mac）」时 App 发它切回来。
    """

    client: bool


@dataclass(frozen=True, slots=True)
class SayAck:
    """手机本机播报的回执（2026-10-21，``say_ack {speech_id, event, …}``）。

    ``event``：``started``（第一块音频交给了播放引擎）/ ``done``（整句从硬件播完）/
    ``aborted``（手机自己停了：按住说话清了播放、``say_abort`` 到了）/ ``failed``
    （一个字都合成不出来）。其余字段是手机量的：``first_audio_ms`` = 收到 ``say`` →
    第一块音频出去；``played_ms`` = 实际播了多久；``cloud_chars`` = 这一句手机直连云端
    合成花掉的字数（系统语音是 0）；``fallback`` = 云端没用上、改用系统语音的原因。
    """

    speech_id: str
    event: str
    provider: str | None = None
    first_audio_ms: int | None = None
    played_ms: int | None = None
    cloud_chars: int = 0
    fallback: str | None = None
    reason: str | None = None


TransportEvent = (
    AudioIn
    | DtmfIn
    | TalkStart
    | TalkEnd
    | TalkInterrupt
    | CallStart
    | CallEnd
    | Mute
    | AsrMode
    | UtteranceStart
    | ClientTranscript
    | TtsMode
    | SayAck
)


class Transport(Protocol):
    """一路通话的双向通道。

    出向沿用 :class:`~voice_gateway.audio.FrameSink` 的 ``send_frame``
    约定——Player 靠它逐帧限速推送，所以 Transport 天然可以直接交给 Player。
    """

    def events(self) -> AsyncIterator[TransportEvent]:
        """迭代入向事件，直到对端挂断。"""
        ...

    async def send_frame(self, pcm_frame: bytes) -> None:
        """发送单个 20ms 音频帧，节奏由调用方控制。"""
        ...

    async def hangup(self) -> None:
        """主动结束这路通话。"""
        ...
