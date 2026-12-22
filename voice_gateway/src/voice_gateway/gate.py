# SPDX-License-Identifier: AGPL-3.0-only
"""持续通话里「哪几秒值得送给火山」的门（2026-09-28）。

手机在通话里把麦克风音频一直送到 Mac（走 Tailscale，不花钱）；花钱的是送进
火山 ASR 的音频秒数。这扇门决定哪一段送：

- **关着**的时候只在内存里留最近 ``preroll`` 那么长的音频（环形缓冲），什么都
  不送。没人说话 = 门关着 = 没有 ASR 请求存在。**这是 2026-09-17 那次烧光额度
  之后必须守住的性质**，见 ``asr.py`` 的 ``begin_utterance``。
- VAD 判定有人声 → **开门**：开一条 ASR 请求，先把预录缓冲里那一段补进去
  （人开口的第一个音节往往在 VAD 确认之前，不补就吞字），之后逐帧送。
- 连续 ``hangover`` 那么久没有人声 → **关门**：收掉这条 ASR 请求（发结束包），
  等定稿。
- **半双工**：agent 在说话（TTS 播放中，以及念完之后再多等一小会儿，因为手机
  端播放有缓冲，回声比服务端晚结束）时门**强制关着**，开着的也立刻关。既防
  回声把 agent 自己的话当成指令（Mac 上出过这个 bug），也不为回声花钱。
  **它是最高优先级**（2026-09-29）：「念完」按**手机那头估计播完**的时刻算
  （``Player.playout_ends_at``），汇报被认领之后合成中（TTS 首包还没来）也算在说；
  「等汇报」那种按计时放开的保持，只能撤掉自己那一条理由，不能越过半双工把门
  打开。见 ``CallSession._half_duplex_hold``。
- **agent 干活时门也关着**（2026-09-28 用户拍板）：任务在跑时旁边的说话不该
  被当成指令，也不该花钱。要插话只有一条路：「按住打断」（``talk_interrupt``），
  它绕过这扇门。规则表见 :func:`voice_gate_open`。
- **任务停下来等你决定时门也关着**（2026-09-28 晚，推翻了同一天早些时候
  「等你时门打开、开口说批准」的决定）：真机上说的「批准。」「嗯。」没被当成
  批准，而是当成新指令派了出去，排在那个等批准的任务后面，用户在屏幕上点完
  批准之后它们才一条条跑起来。决定只认拨号键（1 批准 / 2 拒绝 / 5 自动）、
  屏幕上的批准按钮和自动模式；此时按住打断 = 拒绝这次请求、停掉任务、录新指令。

**纯状态机**：不碰 VAD 模型、不碰 ASR、不看时钟——每喂一帧（20ms）告诉它
「这一帧 VAD 说有没有人声」「此刻是不是该闭嘴」，它回一串动作。时间全按帧数
算，单测可以精确地数到「第 40 帧静音时关门」。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum, auto

from .constants import FRAME_MS


# task-server 会话状态（``SessionStatus``）里门要认的两个值。
AGENT_RUNNING = "running"
AGENT_WAITING = "waiting"


def voice_gate_open(agent_state: str | None, *, speaking: bool) -> bool:
    """持续通话里，此刻门许不许开。

    =====================================  ======
    情况                                    门
    =====================================  ======
    空闲（没有任务在跑，``idle`` / 不知道）   开
    任务在跑（``running``）                  **关**
    任务在等你（``waiting``：批准/选项/计划）  **关**（只认按键，见模块文档）
    agent 在说话（TTS 播放中，半双工）         关
    =====================================  ======

    不认识的状态按「空闲」算：宁可多听一句，也别让用户对着一扇莫名关着的
    门干说。
    """
    if speaking:
        return False
    return agent_state not in (AGENT_RUNNING, AGENT_WAITING)


class GateAction(Enum):
    OPEN = auto()   # 开一条 ASR 请求
    FEED = auto()   # 送这一段音频
    CLOSE = auto()  # 收掉这条 ASR 请求


@dataclass(frozen=True, slots=True)
class GateStep:
    action: GateAction
    # OPEN / CLOSE 不带音频；FEED 带要送的那一段（开门那一刻是预录缓冲 + 当前帧）。
    pcm: bytes = b""
    # CLOSE 为什么关（日志用，2026-10-03）：停顿够久 / agent 在说话或门被规则关着。
    reason: str = ""


CLOSE_HANGOVER = "停顿够久"
CLOSE_MUTED = "闭嘴（agent 在说话 / 在忙 / 接通中）"


class SpeechGate:
    def __init__(
        self,
        *,
        preroll_ms: int = 1000,
        hangover_ms: int = 1500,
        frame_ms: int = FRAME_MS,
    ) -> None:
        self.preroll_frames = max(0, preroll_ms // frame_ms)
        self.hangover_frames = max(1, hangover_ms // frame_ms)
        self._ring: deque[bytes] = deque(maxlen=self.preroll_frames or 1)
        self._open = False
        self._silent = 0
        # 被 force_close 之后（超时闸、松开按住打断、挂断），要先等到一段不是
        # 人声的帧才许再开——不然一直有人声（电视）就一直烧。**半双工闭嘴不再
        # 走这条**（2026-09-30），见 feed 里 muted 那一支。
        self._need_silence = False

    @property
    def is_open(self) -> bool:
        return self._open

    def feed(self, pcm: bytes, *, voiced: bool, muted: bool) -> list[GateStep]:
        """喂一帧。``voiced``：VAD 此刻认为有人声；``muted``：agent 在说话。"""
        if muted:
            # 半双工 / agent 在忙：开着就关，但**不要求**解除之后先安静一下
            # （2026-09-30 推翻 2026-09-28 的「被闭嘴过就先等一帧安静」）。
            # 真机：agent 念完、回声保护期一过用户就接着说「删掉这个 test 文件」，
            # 「删掉」两个字全是人声、被那条规则当成回声尾巴整段扔了（连预录缓冲
            # 都没进），门在「删掉」和「这个」之间那口气上才开，ASR 只听到「这个
            # test 文件。」。回声的防线是解除时刻本身（按手机播完 + 回声保护期算，
            # 见 CallSession._half_duplex_hold）和 echo_guard 的文字比对；VAD 的
            # 收尾只拖 64ms，保护期 600ms 过完它看到的已经是此刻的真声音。
            steps: list[GateStep] = []
            if self._open:
                self._open = False
                self._silent = 0
                steps.append(GateStep(GateAction.CLOSE, reason=CLOSE_MUTED))
            # 闭嘴期间的音频一律不留：预录缓冲里要是存着回声，开门时就会
            # 被当成用户开口前那一段补进去。
            self._ring.clear()
            return steps

        if not self._open:
            if self._need_silence:
                if voiced:
                    # 这句还在往下说（超时强制收尾、松开按住打断之后）：留着当预录，
                    # 别让下一句开头的字没了——但门等到一口气之后才开。
                    if self.preroll_frames:
                        self._ring.append(pcm)
                    return []
                self._need_silence = False
            if not voiced:
                if self.preroll_frames:
                    self._ring.append(pcm)
                return []
            self._open = True
            self._silent = 0
            head = b"".join(self._ring) if self.preroll_frames else b""
            self._ring.clear()
            return [GateStep(GateAction.OPEN), GateStep(GateAction.FEED, head + pcm)]

        # 开着：这一帧照送（停顿里的静音也是这句话的一部分，ASR 断句要用）。
        steps = [GateStep(GateAction.FEED, pcm)]
        if voiced:
            self._silent = 0
            return steps
        self._silent += 1
        if self._silent >= self.hangover_frames:
            self._open = False
            self._silent = 0
            steps.append(GateStep(GateAction.CLOSE, reason=CLOSE_HANGOVER))
        return steps

    def reset(self) -> None:
        """回到刚建好的样子（通话里静音 / 恢复，2026-10-13）。

        门关上、预录缓冲清空、也**不**要求先等一口气：静音之前录进环形缓冲的
        音频是另一段时间的声音，恢复之后的第一句不许把它当开头补进去。调用方
        负责先把开着的那句处理掉（静音时是丢弃）。
        """
        self._open = False
        self._silent = 0
        self._need_silence = False
        self._ring.clear()

    def force_close(self) -> list[GateStep]:
        """立刻关门（半双工、按住超时、挂断）。关着的话什么都不做。"""
        self._need_silence = True
        if not self._open:
            return []
        self._open = False
        self._silent = 0
        return [GateStep(GateAction.CLOSE)]
