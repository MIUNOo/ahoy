"""传输层抽象：一路通话的音频与控制信令从哪来、到哪去。

CallSession 只面对这个接口，不关心对端是 Asterisk 的 AudioSocket
（SIP/Zoiper 路径）还是原生 App 的 WebSocket。入向收敛成两类事件：

- :class:`AudioIn` —— 一段入向 PCM。
- :class:`DtmfIn` —— 一次按键。SIP 路径的 DTMF 和 App 的热键按钮走同一种
  事件，session 不必区分按键是从电话键盘还是屏幕按钮来的。
- :class:`TalkStart` / :class:`TalkEnd` —— App 的「按住说话」按钮。SIP 路径
  永远不发这两个：那边靠 VAD 猜用户有没有开口，而按钮是物理事件，按下就是
  打断、松开就是端点，没有误判。只有 WebSocket 传输层会产生它们。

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
    """


TransportEvent = AudioIn | DtmfIn | TalkStart | TalkEnd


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
