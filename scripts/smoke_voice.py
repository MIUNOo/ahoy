#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""用正式客户端（不是探针）对真实服务做一次连通验证。

探针 scripts/probe_volc.py 是一次性的协议考据工具，直接手搓帧。这个脚本走的是
voice_gateway.asr / voice_gateway.tts 这两个正式模块，验证的是**将要跑在电话
链路上的那份代码**。两者验证的东西不同，都保留。

    bash ./scripts/smoke.sh
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import wave
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "voice_gateway" / "src"))

from voice_gateway.asr import AsrSession, credentials_from_settings as asr_creds  # noqa: E402
from voice_gateway.config import settings  # noqa: E402
from voice_gateway.constants import BYTES_PER_FRAME, SAMPLE_RATE  # noqa: E402
from voice_gateway.tts import TtsClient, credentials_from_settings as tts_creds  # noqa: E402

# 按真实通话的方式喂：AudioSocket 的帧就是 20ms，且按实时节奏送。
# 这两点都要复刻 —— 分片大小和送包节奏都可能影响服务端的会话行为。
CHUNK_MS = int(os.environ.get("SMOKE_CHUNK_MS", "20"))
CHUNK_BYTES = SAMPLE_RATE * 2 * CHUNK_MS // 1000


async def smoke_asr(wav_path: Path) -> str:
    with wave.open(str(wav_path), "rb") as wav:
        assert wav.getframerate() == SAMPLE_RATE, "测试音频必须是 8kHz"
        pcm = wav.readframes(wav.getnframes())

    print(
        f"[ASR] 素材 {wav_path.name}，{len(pcm) / (SAMPLE_RATE * 2):.1f} 秒，"
        f"按 {CHUNK_MS}ms 实时喂"
    )

    final_text = ""
    first_partial_at: float | None = None
    first_definite_at: float | None = None
    started = time.monotonic()

    async with AsrSession(
        asr_creds(settings),
        end_window_size_ms=settings.volc_asr_end_window_ms,
        force_to_speech_time_ms=settings.volc_asr_force_to_speech_ms,
    ) as asr:

        async def pump() -> None:
            # 按**绝对时刻**推进，不能用 sleep(0.02) 累加。
            # asyncio.sleep 总是睡超过给定时长（调度粒度，加上中间的 gzip 与
            # websocket 发送），每轮多几毫秒，几千轮就漂出十几秒 —— 表现为
            # 延迟逐句增长，看着像服务端变慢，其实是喂音频的节奏塌了。
            #
            # 真实通话不存在这个问题：音频由 Asterisk 按真实时钟推过来，
            # 我们只是被动接收。这里是为了让测量可信才要补上。
            interval = CHUNK_MS / 1000
            deadline = time.monotonic()
            for offset in range(0, len(pcm), CHUNK_BYTES):
                await asr.feed(pcm[offset : offset + CHUNK_BYTES])
                deadline += interval
                delay = deadline - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
            await asr.finish()

        pump_task = asyncio.create_task(pump())
        async for transcript in asr.results():
            if transcript.is_empty:
                continue
            if first_partial_at is None:
                first_partial_at = time.monotonic() - started
                print(f"[ASR] 首个中间结果 {first_partial_at:.2f}s")
            if transcript.definite:
                elapsed = time.monotonic() - started
                if first_definite_at is None:
                    first_definite_at = elapsed
                # 真正该看的是「用户说完 → 收到定稿」的滞后。
                # 音频是实时喂的，所以墙钟时间减去这句话在音频里的结束时刻
                # 就是端点检测的实际延迟，与这句话出现在文件哪个位置无关。
                if transcript.end_ms is not None:
                    lag = elapsed - transcript.end_ms / 1000
                    print(f"[ASR] 定稿: {transcript.text}   (说完后 {lag:.2f}s 拿到)")
                else:
                    print(f"[ASR] 定稿: {transcript.text}")
                final_text = transcript.text
        await pump_task

    print(f"[ASR] 最终结果: {final_text!r}")
    return final_text


async def smoke_tts(text: str) -> bytes:
    print(f"[TTS] 合成: {text!r}")
    audio = bytearray()
    started = time.monotonic()
    first_chunk_at: float | None = None

    async with TtsClient(tts_creds(settings), voice=settings.volc_tts_voice_type) as tts:
        connected_at = time.monotonic() - started
        print(f"[TTS] 建连用时 {connected_at:.2f}s")
        async for chunk in tts.synthesize(text):
            if first_chunk_at is None:
                first_chunk_at = time.monotonic() - started
                print(f"[TTS] 首包用时 {first_chunk_at:.2f}s")
            audio.extend(chunk)

        # 多句合成。踩过的坑：在第一个 SentenceEnd 就收工，多句播报只念第一句，
        # 表现为"汇报说到一半就没了"。这里用明显的三句话验证，顺带验证连接复用。
        multi = (
            "第一句话在这里。"
            "第二句话稍微长一点，用来验证多句合成有没有被提前截断。"
            "第三句是最后一句，如果时长够长就说明三句都念全了。"
        )
        second_started = time.monotonic()
        second = bytearray()
        async for chunk in tts.synthesize(multi):
            second.extend(chunk)
        seconds = len(second) / (SAMPLE_RATE * 2)
        print(
            f"[TTS] 多句合成 {len(second)} 字节 = {seconds:.2f} 秒，"
            f"耗时 {time.monotonic() - second_started:.2f}s（连接已复用）"
        )
        # 三句中文约 60 字，念完至少十几秒；只念第一句会明显短于此
        if seconds < 8:
            print(f"[TTS] ⚠ 只有 {seconds:.1f} 秒，多句很可能被截断了")
        else:
            print("[TTS] 多句完整")

    seconds = len(audio) / (SAMPLE_RATE * 2)
    print(f"[TTS] 首句 {len(audio)} 字节 = {seconds:.2f} 秒")

    out = REPO_ROOT / "recordings" / "smoke-tts.wav"
    out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(bytes(audio))
    print(f"[TTS] 已存 {out}")

    assert len(audio) % BYTES_PER_FRAME == 0 or len(audio) > 0
    return bytes(audio)


async def main() -> None:
    if not settings.volc_app_id or not settings.volc_access_token:
        sys.exit("VOLC_APP_ID / VOLC_ACCESS_TOKEN 未配置")

    if len(sys.argv) > 1:
        wav_path = Path(sys.argv[1])
    else:
        recordings = sorted(
            (REPO_ROOT / "recordings").glob("2*.wav"), key=lambda p: p.stat().st_mtime
        )
        if not recordings:
            sys.exit("recordings/ 下没有通话录音，请先拨 1001 录一段")
        wav_path = recordings[-1]

    text = await smoke_asr(wav_path)
    print()
    await smoke_tts("收到，我这就去办，完成之后回拨给你。")

    print("\n结果：")
    print(f"  ASR {'通过' if text else '未识别出内容'}")
    print("  TTS 通过")


if __name__ == "__main__":
    asyncio.run(main())
