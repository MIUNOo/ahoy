#!/usr/bin/env python3
"""命令行版「原生 App」，用来验证 voice-gateway 的 WebSocket 链路（App 重构 M1）。

Mac 麦克风当话筒，空格键当「按住说话」按钮，数字键当热键 —— 不碰 Xcode 就能
跑通整条链路：按住说话派活 → 松开 → 听到答复 → 播报中再按住打断。

先装客户端依赖（网关本身不需要）：

    uv pip install -e 'voice_gateway[client]'      # 或 pip install sounddevice pynput

起网关：

    python -m voice_gateway.ws_server

再跑本脚本：

    python scripts/ws-client.py                       # 默认 toggle：空格一下开始说，再一下结束
    python scripts/ws-client.py --hold                # 真·按住说话（需要 pynput + 辅助功能权限）
    python scripts/ws-client.py --url ws://127.0.0.1:8092 --token secret

按键：空格 = 说话开/关，1/2/3/5/0 = 热键，q 或 Ctrl-C = 退出。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
import termios
import tty
from collections import deque

try:
    import sounddevice as sd
except OSError as exc:  # PortAudio 没装
    raise SystemExit(f"加载 sounddevice 失败（缺 PortAudio？）：{exc}") from exc
except ImportError as exc:
    raise SystemExit(
        "缺客户端依赖。装：uv pip install -e 'voice_gateway[client]'"
    ) from exc

import websockets

# 和网关、电话链路一致：8kHz / 16bit / mono，20ms 一帧 = 160 采样 = 320 字节。
SAMPLE_RATE = 8000
FRAME_SAMPLES = 160
FRAME_BYTES = FRAME_SAMPLES * 2
HOTKEYS = {"1", "2", "3", "5", "0"}


class Playback:
    """把收到的 TTS 音频按帧喂给扬声器。欠数据就补静音，不阻塞。"""

    def __init__(self) -> None:
        self._buf = deque()
        self._stream = sd.RawOutputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=FRAME_SAMPLES,
            callback=self._on_need,
        )

    def _on_need(self, outdata, frames, _time, _status) -> None:
        want = frames * 2
        chunk = bytearray()
        while len(chunk) < want and self._buf:
            chunk += self._buf.popleft()
        if len(chunk) < want:
            chunk += b"\x00" * (want - len(chunk))
        # 多出来的（帧边界不齐时）塞回队首
        if len(chunk) > want:
            self._buf.appendleft(bytes(chunk[want:]))
            chunk = chunk[:want]
        outdata[:] = bytes(chunk)

    def start(self) -> None:
        self._stream.start()

    def feed(self, pcm: bytes) -> None:
        self._buf.append(pcm)

    def flush(self) -> None:
        """本地立刻停播 —— 按下说话键时调，配合服务端打断。"""
        self._buf.clear()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._stream.stop()
            self._stream.close()


class Mic:
    """麦克风采集。只有 talking 为真时才把帧丢进 asyncio 队列。"""

    def __init__(self, loop: asyncio.AbstractEventLoop, out: asyncio.Queue) -> None:
        self._loop = loop
        self._out = out
        self.talking = False
        self._stream = sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=FRAME_SAMPLES,
            callback=self._on_audio,
        )

    def _on_audio(self, indata, _frames, _time, _status) -> None:
        if self.talking:
            self._loop.call_soon_threadsafe(self._out.put_nowait, bytes(indata))

    def start(self) -> None:
        self._stream.start()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._stream.stop()
            self._stream.close()


async def _receiver(ws, playback: Playback) -> None:
    async for raw in ws:
        if isinstance(raw, bytes):
            playback.feed(raw)
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            print(f"\n[非 JSON 文本帧] {raw!r}")
            continue
        kind = msg.get("type")
        if kind == "asr_partial":
            print(f"\r… {msg.get('text', '')}", end="", flush=True)
        elif kind == "asr_final":
            print(f"\r你说：{msg.get('text', '')}" + " " * 8)
        elif kind == "say_start":
            print(f"agent：{msg.get('text', '')}")
        elif kind == "say_end":
            pass
        elif kind == "error":
            print(f"\n[服务端拒绝] {msg.get('message')}")
        else:
            print(f"\n[未知帧] {msg}")


async def _mic_pump(ws, mic_out: asyncio.Queue) -> None:
    while True:
        frame = await mic_out.get()
        with contextlib.suppress(websockets.ConnectionClosed):
            await ws.send(frame)


async def _keys_toggle(ws, mic: Mic, playback: Playback, quit_evt: asyncio.Event) -> None:
    """toggle 模式：不需要额外权限，任何终端都能用。

    按键走 add_reader 而不是丢给线程池读 stdin：后者在 Ctrl-C 时会留一个卡在
    ``read()`` 里的线程，解释器退出前要等它，表现就是「按了 Ctrl-C 不退，还得
    再敲一下键」。
    """
    loop = asyncio.get_running_loop()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    keys: asyncio.Queue[str] = asyncio.Queue()

    def on_readable() -> None:
        if ch := os.read(fd, 1).decode(errors="ignore"):
            keys.put_nowait(ch)

    tty.setcbreak(fd)
    loop.add_reader(fd, on_readable)
    try:
        while not quit_evt.is_set():
            ch = await keys.get()
            if not ch or ch in ("q", "\x03", "\x04"):
                break
            if ch == " ":
                if mic.talking:
                    mic.talking = False
                    await ws.send(json.dumps({"type": "talk_end"}))
                    print("[松开]")
                else:
                    playback.flush()
                    mic.talking = True
                    await ws.send(json.dumps({"type": "talk_start"}))
                    print("[按住] 说话中…（再按空格结束）")
            elif ch in HOTKEYS:
                await ws.send(json.dumps({"type": "hotkey", "key": ch}))
                print(f"[热键 {ch}]")
    finally:
        loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        quit_evt.set()


async def _keys_hold(ws, mic: Mic, playback: Playback, quit_evt: asyncio.Event) -> None:
    """--hold：真·按住说话。需要 pynput，macOS 首次会要辅助功能权限。"""
    try:
        from pynput import keyboard
    except ImportError as exc:
        raise SystemExit("--hold 需要 pynput：pip install pynput") from exc

    loop = asyncio.get_running_loop()

    def send(obj: dict) -> None:
        asyncio.run_coroutine_threadsafe(ws.send(json.dumps(obj)), loop)

    def on_press(key) -> None:
        if key == keyboard.Key.space and not mic.talking:
            playback.flush()
            mic.talking = True
            send({"type": "talk_start"})
            print("[按住] 说话中…")
        elif key == keyboard.Key.esc:
            loop.call_soon_threadsafe(quit_evt.set)
        else:
            ch = getattr(key, "char", None)
            if ch in HOTKEYS:
                send({"type": "hotkey", "key": ch})
                print(f"[热键 {ch}]")

    def on_release(key) -> None:
        if key == keyboard.Key.space and mic.talking:
            mic.talking = False
            send({"type": "talk_end"})
            print("[松开]")

    listener = keyboard.Listener(on_press=on_press, on_release=on_release)
    listener.start()
    try:
        await quit_evt.wait()
    finally:
        listener.stop()


async def run(args: argparse.Namespace) -> None:
    loop = asyncio.get_running_loop()
    quit_evt = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, quit_evt.set)

    print(f"连接 {args.url} …")
    try:
        ws = await websockets.connect(args.url, max_size=None)
    except OSError as exc:
        raise SystemExit(f"连不上网关：{exc}\n先起 `python -m voice_gateway.ws_server`") from exc

    hello = {"type": "hello"}
    if args.token:
        hello["token"] = args.token
    if args.device_token:
        hello["device_token"] = args.device_token
    await ws.send(json.dumps(hello))
    print("已握手。" + ("按住说话（hold）模式。" if args.hold else "空格开始/结束说话，1/2/3/5/0 热键，q 退出。"))

    playback = Playback()
    mic_out: asyncio.Queue[bytes] = asyncio.Queue()
    mic = Mic(loop, mic_out)
    playback.start()
    mic.start()

    keys = _keys_hold if args.hold else _keys_toggle
    tasks = [
        asyncio.create_task(_receiver(ws, playback), name="receiver"),
        asyncio.create_task(_mic_pump(ws, mic_out), name="mic-pump"),
        asyncio.create_task(keys(ws, mic, playback, quit_evt), name="keys"),
    ]
    quit_task = asyncio.create_task(quit_evt.wait(), name="quit")
    try:
        # 任一条腿先倒下（连接断、按了 q、收到信号）就整体收摊
        await asyncio.wait([*tasks, quit_task], return_when=asyncio.FIRST_COMPLETED)
    finally:
        with contextlib.suppress(websockets.ConnectionClosed):
            await ws.send(json.dumps({"type": "bye"}))
        for t in (*tasks, quit_task):
            t.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*tasks, quit_task, return_exceptions=True)
        mic.close()
        playback.close()
        await ws.close()
        print("\n已退出。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="ws://127.0.0.1:8092", help="网关 WS 地址")
    parser.add_argument("--token", default="", help="鉴权令牌，对应 WS_AUTH_TOKEN")
    parser.add_argument("--device-token", default="", help="模拟上报的 APNs 设备令牌（M4 才用）")
    parser.add_argument("--hold", action="store_true", help="真·按住说话（需要 pynput）")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
