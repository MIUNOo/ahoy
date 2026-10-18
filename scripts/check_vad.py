#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""拿真实通话录音验证 VAD 的切分效果。

合成信号证明不了什么 —— Silero 是在真实语音上训练的。唯一有意义的检验是：
把 M2 录下的真实电话音频喂进去，看它切出来的语音段和 ASR 给的词级时间戳
对不对得上。

    /opt/speech2agent/venv/bin/python scripts/check_vad.py [某个.wav]
"""

from __future__ import annotations

import sys
import time
import wave
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "voice_gateway" / "src"))

from voice_gateway.constants import BYTES_PER_FRAME  # noqa: E402
from voice_gateway.vad import VadEvent, VoiceActivityDetector  # noqa: E402


def main() -> None:
    if len(sys.argv) > 1:
        wav_path = Path(sys.argv[1])
    else:
        candidates = sorted(
            (REPO_ROOT / "recordings").glob("2*.wav"), key=lambda p: p.stat().st_mtime
        )
        if not candidates:
            sys.exit("recordings/ 下没有通话录音")
        wav_path = candidates[-1]

    with wave.open(str(wav_path), "rb") as wav:
        rate = wav.getframerate()
        pcm = wav.readframes(wav.getnframes())

    duration = len(pcm) / (rate * 2)
    print(f"素材: {wav_path.name}  {rate}Hz  {duration:.2f} 秒\n")

    vad = VoiceActivityDetector(sample_rate=rate)
    segments: list[tuple[int, int]] = []
    speech_start: int | None = None

    started = time.monotonic()
    # 按 AudioSocket 的真实帧长喂，验证 20ms 帧与 32ms 窗口的错位处理
    for offset in range(0, len(pcm), BYTES_PER_FRAME):
        for result in vad.feed(pcm[offset : offset + BYTES_PER_FRAME]):
            if result.event is VadEvent.SPEECH_START:
                speech_start = result.at_ms
                print(f"  {result.at_ms / 1000:>6.2f}s  开始说话  (p={result.probability:.3f})")
            else:
                print(f"  {result.at_ms / 1000:>6.2f}s  说完了    (p={result.probability:.3f})")
                if speech_start is not None:
                    segments.append((speech_start, result.at_ms))
                    speech_start = None

    if speech_start is not None:
        segments.append((speech_start, int(duration * 1000)))

    elapsed = time.monotonic() - started
    speech_ms = sum(end - start for start, end in segments)

    print(f"\n切出 {len(segments)} 个语音段：")
    for start, end in segments:
        print(f"  {start / 1000:>6.2f}s – {end / 1000:>6.2f}s   ({(end - start) / 1000:.2f} 秒)")

    print(f"\n语音占比 {speech_ms / 1000 / duration * 100:.0f}%")
    print(f"处理 {duration:.1f} 秒音频耗时 {elapsed:.2f} 秒 "
          f"(实时率 {duration / elapsed:.0f}x)")

    if not segments:
        print("\n没有切出任何语音段 —— VAD 参数或采样率有问题。")
        sys.exit(1)

    _print_probability_trace(pcm, rate)


def _print_probability_trace(pcm: bytes, rate: int, bucket_ms: int = 200) -> None:
    """按时间打印语音概率曲线。

    切分结果和 ASR 时间戳对不上时，光看事件没用 —— 要看原始概率分布，
    才知道是阈值定高了还是模型压根没反应。
    """
    print(f"\n概率曲线（每 {bucket_ms}ms 取最大值）：")
    vad = VoiceActivityDetector(sample_rate=rate, start_threshold=1.1)  # 只求概率，不触发事件
    per_bucket: dict[int, float] = {}

    for offset in range(0, len(pcm), BYTES_PER_FRAME):
        list(vad.feed(pcm[offset : offset + BYTES_PER_FRAME]))
        bucket = vad._elapsed_ms // bucket_ms
        per_bucket[bucket] = max(per_bucket.get(bucket, 0.0), vad.last_probability)

    for bucket in sorted(per_bucket):
        probability = per_bucket[bucket]
        bar = "█" * int(probability * 40)
        flag = ""
        if probability >= 0.5:
            flag = "  ← 超过 0.5"
        elif probability >= 0.3:
            flag = "  ← 超过 0.3"
        print(f"  {bucket * bucket_ms / 1000:>5.1f}s  {probability:.3f} {bar}{flag}")


if __name__ == "__main__":
    main()
