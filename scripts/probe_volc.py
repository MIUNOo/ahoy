#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""拿真实凭据探测火山引擎语音服务，验证协议实现。

官方文档站是 JS 渲染的、抓不到正文，二手博客又只覆盖了 HTTP 那套接口。
与其继续考据，不如直接打真实服务看它怎么回。

用法（在 WSL 里）::

    PYTHONPATH=voice_gateway/src /opt/speech2agent/venv/bin/python \\
        scripts/probe_volc.py asr recordings/xxx.wav
    PYTHONPATH=voice_gateway/src /opt/speech2agent/venv/bin/python \\
        scripts/probe_volc.py tts "你好，任务已经完成"

它会把每一帧的头字段、事件码和 JSON 原样打出来，方便对照调整协议实现。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
import wave
from pathlib import Path

import websockets

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "voice_gateway" / "src"))

from voice_gateway.volc_protocol import (  # noqa: E402
    Compression,
    Credentials,
    Flags,
    MessageType,
    Serialization,
    TtsEvent,
    build,
    json_payload,
    parse,
)

ASR_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
ASR_RESOURCE = "volc.seedasr.sauc.duration"
TTS_URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
TTS_RESOURCE = "seed-tts-2.0"

# 每次上行的音频时长，100ms 是流式识别常见的分片粒度
CHUNK_MS = 100


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    env_file = REPO_ROOT / ".env"
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip()
    return env


def dump(label: str, raw: bytes) -> None:
    print(f"\n--- {label}  ({len(raw)} 字节) ---")
    print(f"  头字节: {raw[:4].hex(' ')}")
    try:
        msg = parse(raw)
    except Exception as exc:  # 探针要能在协议不对时也给出线索
        print(f"  解析失败: {exc}")
        print(f"  原始: {raw[:120].hex(' ')}")
        return
    print(
        f"  type={msg.type!r} flags={msg.flags:#06b} "
        f"seq={msg.sequence} event={msg.event} session={msg.session_id}"
    )
    if msg.payload:
        try:
            print("  JSON:", json.dumps(msg.json(), ensure_ascii=False)[:600])
        except Exception:
            print(f"  二进制载荷 {len(msg.payload)} 字节: {msg.payload[:60].hex(' ')}")


async def probe_asr(creds: Credentials, wav_path: Path, chunk_ms: int = CHUNK_MS) -> None:
    with wave.open(str(wav_path), "rb") as wav:
        rate = wav.getframerate()
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        pcm = wav.readframes(wav.getnframes())

    print(f"音频: {wav_path.name}  {rate}Hz {channels}ch {width * 8}bit  {len(pcm)} 字节")

    request_id = str(uuid.uuid4())
    headers = creds.headers(request_id, connect_id=str(uuid.uuid4()))
    print(f"连接 {ASR_URL}")
    print(f"  resource={creds.resource_id}  request_id={request_id}")

    async with websockets.connect(
        ASR_URL, additional_headers=headers, max_size=None
    ) as ws:
        print(f"  握手成功，响应头 X-Tt-Logid={ws.response.headers.get('X-Tt-Logid')}")

        config = {
            "user": {"uid": "speech2agent-probe"},
            "audio": {
                "format": "pcm",
                "codec": "raw",
                "rate": rate,
                "bits": width * 8,
                "channel": channels,
            },
            "request": {
                "model_name": "bigmodel",
                "enable_itn": True,
                "enable_punc": True,
                "show_utterances": True,
            },
        }
        await ws.send(
            build(
                MessageType.FULL_CLIENT_REQUEST,
                json_payload(config),
                flags=Flags.POSITIVE_SEQUENCE,
                sequence=1,
                serialization=Serialization.JSON,
                compression=Compression.GZIP,
            )
        )
        dump("配置响应", await asyncio.wait_for(ws.recv(), 10))

        chunk_bytes = rate * width * channels * chunk_ms // 1000
        chunks = [pcm[i : i + chunk_bytes] for i in range(0, len(pcm), chunk_bytes)]
        print(f"\n分 {len(chunks)} 片上行，每片 {chunk_ms}ms（{chunk_bytes} 字节）")

        seq = 1
        for index, chunk in enumerate(chunks):
            last = index == len(chunks) - 1
            seq += 1
            await ws.send(
                build(
                    MessageType.AUDIO_ONLY_REQUEST,
                    chunk,
                    flags=Flags.NEGATIVE_SEQUENCE if last else Flags.POSITIVE_SEQUENCE,
                    sequence=-seq if last else seq,
                    serialization=Serialization.NONE,
                    compression=Compression.GZIP,
                )
            )
            try:
                reply = await asyncio.wait_for(ws.recv(), 0.2)
            except asyncio.TimeoutError:
                continue
            dump(f"第 {index + 1}/{len(chunks)} 片后的响应", reply)

        print("\n等待收尾结果…")
        for _ in range(20):
            try:
                dump("收尾", await asyncio.wait_for(ws.recv(), 5))
            except asyncio.TimeoutError:
                break
            except websockets.ConnectionClosed as exc:
                print(f"  连接关闭: {exc}")
                break


async def probe_tts(creds: Credentials, text: str, voice: str) -> None:
    request_id = str(uuid.uuid4())
    connect_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    headers = creds.headers(request_id, connect_id=connect_id)
    print(f"连接 {TTS_URL}")
    print(f"  resource={creds.resource_id}  voice={voice}")

    async with websockets.connect(
        TTS_URL, additional_headers=headers, max_size=None
    ) as ws:
        print(f"  握手成功，响应头 X-Tt-Logid={ws.response.headers.get('X-Tt-Logid')}")

        await ws.send(
            build(
                MessageType.FULL_CLIENT_REQUEST,
                json_payload({}),
                flags=Flags.WITH_EVENT,
                event=TtsEvent.START_CONNECTION,
                compression=Compression.GZIP,
            )
        )
        dump("StartConnection 响应", await asyncio.wait_for(ws.recv(), 10))

        session_cfg = {
            "user": {"uid": "speech2agent-probe"},
            "event": int(TtsEvent.START_SESSION),
            "namespace": "BidirectionalTTS",
            "req_params": {
                "speaker": voice,
                "audio_params": {"format": "pcm", "sample_rate": 8000},
            },
        }
        await ws.send(
            build(
                MessageType.FULL_CLIENT_REQUEST,
                json_payload(session_cfg),
                flags=Flags.WITH_EVENT,
                event=TtsEvent.START_SESSION,
                session_id=session_id,
                compression=Compression.GZIP,
            )
        )
        dump("StartSession 响应", await asyncio.wait_for(ws.recv(), 10))

        task = {
            "user": {"uid": "speech2agent-probe"},
            "event": int(TtsEvent.TASK_REQUEST),
            "namespace": "BidirectionalTTS",
            "req_params": {
                "text": text,
                "speaker": voice,
                "audio_params": {"format": "pcm", "sample_rate": 8000},
            },
        }
        await ws.send(
            build(
                MessageType.FULL_CLIENT_REQUEST,
                json_payload(task),
                flags=Flags.WITH_EVENT,
                event=TtsEvent.TASK_REQUEST,
                session_id=session_id,
                compression=Compression.GZIP,
            )
        )

        audio = bytearray()
        for _ in range(200):
            try:
                raw = await asyncio.wait_for(ws.recv(), 10)
            except asyncio.TimeoutError:
                print("  等待超时")
                break
            except websockets.ConnectionClosed as exc:
                print(f"  连接关闭: {exc}")
                break
            msg = parse(raw)
            if msg.type == MessageType.AUDIO_ONLY_RESPONSE and msg.payload:
                audio.extend(msg.payload)
                print(f"  收到音频 {len(msg.payload)} 字节，累计 {len(audio)}")
            else:
                dump("事件", raw)
            if msg.event == TtsEvent.SESSION_FINISHED:
                break

        if audio:
            out = REPO_ROOT / "recordings" / "tts-probe.wav"
            out.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(out), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(8000)
                wav.writeframes(bytes(audio))
            print(f"\n合成音频已存 {out}  ({len(audio)} 字节)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)

    asr = sub.add_parser("asr", help="用一段 wav 探测流式识别")
    asr.add_argument("wav", type=Path)
    # 分片大小是排查实时会话没有识别结果时的关键变量：
    # AudioSocket 的帧是 20ms，而探针默认按 100ms 送。
    asr.add_argument("--chunk-ms", type=int, default=CHUNK_MS)

    tts = sub.add_parser("tts", help="合成一段文字")
    tts.add_argument("text")
    tts.add_argument("--voice", default="zh_female_xiaohe_uranus_bigtts")

    args = parser.parse_args()
    env = load_env()
    app_id = env.get("VOLC_APP_ID", "")
    token = env.get("VOLC_ACCESS_TOKEN", "")
    if not app_id or not token:
        sys.exit("VOLC_APP_ID / VOLC_ACCESS_TOKEN 未配置")

    if args.mode == "asr":
        creds = Credentials(app_id, token, ASR_RESOURCE)
        asyncio.run(probe_asr(creds, args.wav, args.chunk_ms))
    else:
        creds = Credentials(app_id, token, TTS_RESOURCE)
        asyncio.run(probe_tts(creds, args.text, args.voice))


if __name__ == "__main__":
    main()
