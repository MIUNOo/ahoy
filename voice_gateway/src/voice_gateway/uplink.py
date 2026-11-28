# SPDX-License-Identifier: AGPL-3.0-only
"""上行音频的账：App 送来了多少、送进火山多少（2026-09-28）。

**为什么要它**：iPhone 真机上「语音没被识别」那一次，网关日志里只有
``ASR 会话已建立`` → ``松开说话`` → ``fail to resample``，看不出 App 到底送没送
音频。App 那边其实一帧都没送（采集断了），服务端却照样开了一条 ASR 请求、发了
一个空的结束包，换回一句谁都看不懂的英文报错，还白花一次往返。

这里只管记数，纯逻辑、不碰网络，单测直接数：

- :class:`UtteranceTally`：**一句话**（按住说话一次，或持续通话里开门到关门
  一次）从 App 收到多少帧/字节、送进 ASR 多少秒。收尾时打成一行日志。
- :class:`CallUplinkStats`：**一通持续通话**从 App 收到多少帧、最响的一帧有多
  响、VAD 最高给过多少分。「帧数是 0」「帧数正常但全是数字静音」「有声音但
  VAD 不认」三种病因，在这一行上一眼分得开。
"""

from __future__ import annotations

import math
import sys
from array import array
from dataclasses import dataclass

from .constants import BYTES_PER_FRAME, SAMPLE_RATE, SAMPLE_WIDTH
from .i18n import LANG_ZH, t

# 一句话一帧音频都没收到时，送给 App 的那句人话（走 error 帧，横幅上显示）。
NO_AUDIO_MESSAGE = t("no_ptt_audio", LANG_ZH)

# 峰值低于这个数（16bit 满幅 32767）就当「数字静音」：真实麦克风哪怕在安静
# 房间里也有几十个 LSB 的底噪，全 0 或只差一两个 LSB 说明采集那头送的是
# 填充出来的静音，不是真的在收音。
DIGITAL_SILENCE_PEAK = 2


def pcm_peak(pcm: bytes) -> int:
    """一段 16bit 小端 PCM 的绝对峰值（0–32768）。"""
    usable = len(pcm) - len(pcm) % SAMPLE_WIDTH
    if usable <= 0:
        return 0
    samples = array("h")
    samples.frombytes(pcm[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    return max((abs(s) for s in samples), default=0)


def peak_dbfs(peak: int) -> float | None:
    """峰值换成 dBFS（满幅 = 0）。全 0 返回 None——「负无穷」写进日志没人看得懂。"""
    if peak <= 0:
        return None
    return round(20 * math.log10(min(peak, 32767) / 32767), 1)


def describe_peak(peak: int) -> str:
    db = peak_dbfs(peak)
    if db is None:
        return "全是 0（数字静音）"
    if peak <= DIGITAL_SILENCE_PEAK:
        return f"{db} dBFS（接近数字静音）"
    return f"{db} dBFS"


@dataclass(slots=True)
class UtteranceTally:
    """一句话的账。按下（或开门）时新建一个，收尾时读。"""

    frames_in: int = 0
    bytes_in: int = 0
    bytes_to_asr: int = 0
    peak: int = 0
    # 持续通话里门开的那种（2026-10-03）：这通电话里门开的第几句、对应第几条 ASR 请求、
    # 「等尾巴时又开口」续上时把前面多少字节一起补进了这条请求、门开着时收到几帧全 0。
    utterance: int | None = None
    request: int | None = None
    carried_bytes: int = 0
    zero_frames: int = 0

    def note_in(self, pcm: bytes) -> None:
        """从 App 收到一段（通常就是一帧 320 字节）。"""
        if not pcm:
            return
        self.frames_in += 1
        self.bytes_in += len(pcm)
        self.peak = max(self.peak, pcm_peak(pcm))

    def note_fed(self, pcm: bytes) -> None:
        """送进了 ASR 一段。"""
        self.bytes_to_asr += len(pcm)

    @property
    def empty(self) -> bool:
        """一个字节都没收到——这一句不该去开 ASR 请求。"""
        return self.bytes_in == 0

    @property
    def seconds_to_asr(self) -> float:
        return round(self.bytes_to_asr / (SAMPLE_RATE * SAMPLE_WIDTH), 2)

    @property
    def expected_frames(self) -> int:
        """按字节数折算的 20ms 帧数（App 按 320 字节一帧送，正常时等于 frames_in）。"""
        return self.bytes_in // BYTES_PER_FRAME

    def log_fields(self) -> dict[str, object]:
        fields: dict[str, object] = {
            "收到帧": self.frames_in,
            "收到字节": self.bytes_in,
            "送进ASR秒": self.seconds_to_asr,
            "峰值": describe_peak(self.peak),
        }
        if self.utterance is not None:
            fields["句号"] = self.utterance
        if self.request is not None:
            fields["请求号"] = self.request
        if self.carried_bytes:
            fields["补进前文秒"] = round(self.carried_bytes / (SAMPLE_RATE * SAMPLE_WIDTH), 2)
        if self.zero_frames:
            fields["全0帧"] = self.zero_frames
        return fields


@dataclass(slots=True)
class CallUplinkStats:
    """一通持续通话的上行账。``call_start`` 时新建，``call_end`` 时读。"""

    frames_in: int = 0
    bytes_in: int = 0
    peak: int = 0
    max_vad_probability: float = 0.0
    utterances: int = 0
    # 「通话 N 秒体检」那一行打过没有（只打一次）。
    checked: bool = False

    def note_in(self, pcm: bytes, vad_probability: float | None = None) -> None:
        if not pcm:
            return
        self.frames_in += 1
        self.bytes_in += len(pcm)
        self.peak = max(self.peak, pcm_peak(pcm))
        if vad_probability is not None:
            self.max_vad_probability = max(self.max_vad_probability, vad_probability)

    @property
    def seconds_in(self) -> float:
        return round(self.bytes_in / (SAMPLE_RATE * SAMPLE_WIDTH), 1)

    def verdict(self) -> str:
        """一句话说清这通电话的上行是什么形状。"""
        if self.frames_in == 0:
            return "一帧音频都没收到——App 那边没采到声音"
        if self.peak <= DIGITAL_SILENCE_PEAK:
            return "收到了音频但全是数字静音——App 的采集在送填充的空帧"
        if self.utterances == 0 and self.max_vad_probability < 0.3:
            return "有声音但 VAD 从没认成人声（太小声，或者送上来的不是人声）"
        return "上行正常"

    def log_fields(self) -> dict[str, object]:
        return {
            "收到帧": self.frames_in,
            "收到秒": self.seconds_in,
            "峰值": describe_peak(self.peak),
            "VAD最高分": round(self.max_vad_probability, 2),
            "开过几句": self.utterances,
            "判断": self.verdict(),
        }
