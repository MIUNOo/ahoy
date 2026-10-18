#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""命令行版「原生 App」，用来验证 voice-gateway 的 WebSocket 链路（App 重构 M1 / M3）。

Mac 麦克风当话筒，空格键当「按住说话」按钮，数字键当热键 —— 不碰 Xcode 就能
跑通整条链路：按住说话派活 → 松开 → 听到答复 → 播报中再按住打断。

M3 起它还是个**终端**：连上先打印会话列表，`--session` 选一个进去，之后这个
会话的 transcript 逐条滚出来（工具结果折叠成一行摘要），权限请求就是其中一行，
按 y / n / a 当场答。

先装客户端依赖（网关本身不需要）：

    uv pip install -e 'voice_gateway[client]'      # 或 pip install sounddevice pynput

起网关（日常由 launchd 托管，见 scripts/install-launchagents.sh）：

    ./scripts/gatewayctl.sh start ws        # 托管着就交给 launchd，没装就手工拉起
    ./scripts/gatewayctl.sh status ws

没装 LaunchAgent 时也可以直接跑 `python -m voice_gateway.ws_server`，但别和
托管的实例同时开，两边抢 8092。另外：`.env` 里 WS_HOST 绑非回环地址时必须
设 WS_AUTH_TOKEN，否则网关拒绝启动 —— 本脚本用 `--token` 传同一个值。

再跑本脚本：

    python scripts/ws-client.py                       # 默认 toggle：空格一下开始说，再一下结束
    python scripts/ws-client.py --hold                # 真·按住说话（需要 pynput + 辅助功能权限）
    python scripts/ws-client.py --url ws://127.0.0.1:8092 --token secret
    python scripts/ws-client.py --session new --workdir ~/Projects/demo
    python scripts/ws-client.py --session 4c3b6d65cec8      # 接着某个会话聊

按键：空格 = 说话开/关，y/n/a = 权限允许/拒绝/本会话总是允许，
数字键 = 岔路口选项（没有岔路口时是老热键 1/2/3/5/0），q 或 Ctrl-C = 退出。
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
# 权限按钮。三个键对应 App 上那三个按钮，语义一模一样。
PERMISSION_KEYS = {"y": "allow", "n": "deny", "a": "allow_always"}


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


def _short(text: str, limit: int = 72) -> str:
    """折成一行。工具结果动辄几千行，终端里要的是"它干了什么"。"""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _tool_summary(name: str, data: dict) -> str:
    """一次工具调用的一行摘要。

    按工具挑最有信息量的那个入参：Bash 是命令，读写是路径，抓网页是 URL。
    整个 input 打出来的话，一次 Edit 就能刷满半屏（它带着 old/new 全文）。
    """
    if not isinstance(data, dict):
        return ""
    for key in ("command", "file_path", "pattern", "url", "path", "prompt"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return _short(value)
    return _short(json.dumps(data, ensure_ascii=False)) if data else ""


class Terminal:
    """把收到的帧渲染成终端式 transcript，并记着当前挂着的那条权限请求。

    渲染规则照方案文档「可视化 = 终端」那一节：逐条如实回放，工具结果折叠成
    一行摘要，权限请求就是其中一行、按钮内联。
    """

    def __init__(self) -> None:
        self.agent_session_id: str | None = None
        # 当前挂着的权限请求（本会话的）。y/n/a 和数字键就是照它决定含义的。
        self.pending: dict | None = None
        # 收到过的所有权限请求，按 request_id 存着。
        #
        # 为什么要存：服务端在**握手之后**就把挂着的请求补过来了（不然后连
        # 上来的人一个按钮都看不到），而那一刻我们还没收到 session_open 的
        # 答复，不知道自己绑在哪个会话上——于是本会话的请求会被当成"别的
        # 会话的"报掉，按 y 也没反应。存下来，绑定之后再认领一次。
        self.requests: dict[str, dict] = {}
        self.shown: set[str] = set()
        # 已经收到的最大 transcript seq。断线重连时带回去补齐。
        self.last_seq = 0
        # tool_use_id -> 工具名，给工具结果那行认领用
        self._tools: dict[str, str] = {}

    # ── 帧 ──────────────────────────────────────────────

    def on_frame(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "asr_partial":
            print(f"\r… {msg.get('text', '')}", end="", flush=True)
        elif kind == "asr_final":
            print(f"\r你说：{msg.get('text', '')}" + " " * 8)
        elif kind == "say_start":
            print(f"agent：{msg.get('text', '')}")
        elif kind == "say_end":
            pass
        elif kind == "session_list":
            self._session_list(msg.get("sessions") or [])
        elif kind == "session_event":
            self._session_event(msg.get("session") or {}, bool(msg.get("bound")))
        elif kind == "transcript":
            self._transcript(msg)
        elif kind == "permission_request":
            self._permission(msg)
        elif kind == "task_event":
            pass  # 状态变化在 transcript 和 session_event 里都看得到，不重复刷屏
        elif kind == "error":
            print(f"\n[服务端] {msg.get('message')}")
        else:
            print(f"\n[未知帧] {msg}")

    def _session_list(self, sessions: list) -> None:
        print("\n会话列表：")
        if not sessions:
            print("  （还没有会话）")
        for row in sessions:
            mark = "*" if row.get("id") == self.agent_session_id else " "
            print(
                f" {mark} {row.get('id')}  {row.get('status', ''):<8}"
                f"{_short(row.get('title') or '（未命名）', 30):<32}{row.get('workdir', '')}"
            )
        print()

    def _session_event(self, session: dict, bound: bool = False) -> None:
        if bound:
            # 服务端说"你现在绑在这个会话上"。可能是我们 session_open 的答复，
            # 也可能是没发 session_open 就派活、由服务端替我们选的那个。
            self.agent_session_id = session.get("id")
            print(
                f"\n== 会话 {self.agent_session_id}"
                f"  {session.get('title') or '（未命名）'}"
                f"  {session.get('workdir', '')} =="
            )
            # 绑定之前收到的请求现在才认得出是不是自己的
            for request in list(self.requests.values()):
                if (
                    request.get("session_id") == self.agent_session_id
                    and request["request_id"] not in self.shown
                ):
                    self._show_request(request)
            return
        if session.get("id") == self.agent_session_id:
            print(f"[会话 {_short(session.get('title') or '', 20)} → {session.get('status')}]")
        else:
            # 别的会话也要显示：列表页上那个圆点就是这条
            print(
                f"[其它会话 {session.get('id')} → {session.get('status')}"
                f" {_short(session.get('title') or '', 16)}]"
            )

    def _transcript(self, msg: dict) -> None:
        seq = int(msg.get("seq") or 0)
        self.last_seq = max(self.last_seq, seq)
        event = msg.get("event") or {}
        kind = event.get("kind")
        payload = event.get("payload") or {}

        if kind == "user_instruction":
            print(f"\n▶ 你：{payload.get('text', '')}")
        elif kind == "assistant_text":
            print(f"  {payload.get('text', '').strip()}")
        elif kind == "tool_use":
            name = payload.get("name") or "?"
            self._tools[str(payload.get("tool_use_id"))] = name
            print(f"  · {name}  {_tool_summary(name, payload.get('input') or {})}")
        elif kind == "tool_result":
            name = self._tools.get(str(payload.get("tool_use_id")), "")
            mark = "✖" if payload.get("is_error") else "→"
            body = _short(payload.get("content") or "")
            print(f"    {mark} {name} {body}".rstrip())
        elif kind == "permission_decision":
            # 这一行由 permission_request 帧那边负责显示按钮，这里只报结果
            print("    ✓ 已放行" if payload.get("allow") else "    ✗ 已拒绝")
            self.pending = None
        elif kind == "result":
            seconds = (payload.get("duration_ms") or 0) / 1000
            cost = payload.get("cost_usd")
            money = f" ${cost:.2f}" if isinstance(cost, (int, float)) else ""
            print(f"  ✔ 回合结束  {seconds:.0f}s{money}")
        elif kind == "error":
            print(f"  ✖ {payload.get('message', '')}")
        elif kind == "file_diff":
            # 文件改动（2026-10-02）：只打一行摘要；完整 diff 走 diff_fetch 帧。
            note = "  内容已隐藏" if payload.get("sensitive") else ""
            print(
                f"    ✎ {payload.get('path', '')}  "
                f"+{payload.get('added', 0)} −{payload.get('removed', 0)}{note}"
            )
        elif kind == "change_summary":
            files = payload.get("files") or []
            print(
                f"  本次改了 {len(files)} 个文件  "
                f"+{payload.get('added', 0)} −{payload.get('removed', 0)}"
            )
        elif kind == "permission_request":
            # 按钮那一行由专门的 permission_request 帧打（它才带 request_id）
            pass

    def _permission(self, msg: dict) -> None:
        request_id = msg.get("request_id")
        if not request_id or request_id in self.shown:
            return
        self.requests[request_id] = msg
        if msg.get("session_id") != self.agent_session_id:
            # 别的会话在等授权：报一声但不抢按键——按键永远对准当前会话，
            # 否则用户按 y 批的是屏幕上没显示的那件事。（列表页上这就是红点。）
            print(f"\n[其它会话 {msg.get('session_id')} 在等授权]")
            return
        self._show_request(msg)

    def _show_request(self, msg: dict) -> None:
        self.shown.add(msg["request_id"])
        self.pending = msg
        if msg.get("kind") == "choice":
            options = msg.get("options") or []
            picks = " / ".join(f"{i} {o}" for i, o in enumerate(options, 1))
            print(f"\n❓ {msg.get('question') or msg.get('description')}  [{picks}]")
            return
        print(
            f"\n⚠ 需要授权：{msg.get('tool')}  {_short(msg.get('description') or '')}"
            "\n  [y 允许 / n 拒绝 / a 本会话总是]"
        )

    # ── 按键 ────────────────────────────────────────────

    def permission_frame(self, key: str) -> dict | None:
        """y/n/a 按下时该发什么。没有挂着的请求就返回 None。"""
        if self.pending is None or self.pending.get("kind") == "choice":
            return None
        return {
            "type": "permission",
            "request_id": self.pending["request_id"],
            "decision": PERMISSION_KEYS[key],
        }

    def digit_frame(self, digit: str) -> dict:
        """数字键：岔路口挂着时是选项，否则还是老热键。

        和电话上的规则一致（dialog.hotkeys_for）：choice 挂着的那个窗口里
        "批准/否决"本来就无事可批，1234 临时变成选项不算抢了什么。
        """
        if self.pending is not None and self.pending.get("kind") == "choice":
            return {
                "type": "answer",
                "request_id": self.pending["request_id"],
                "choice": int(digit),
            }
        return {"type": "hotkey", "key": digit}


async def _receiver(ws, playback: Playback, term: Terminal) -> None:
    async for raw in ws:
        if isinstance(raw, bytes):
            playback.feed(raw)
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            print(f"\n[非 JSON 文本帧] {raw!r}")
            continue
        term.on_frame(msg)


async def _mic_pump(ws, mic_out: asyncio.Queue) -> None:
    while True:
        frame = await mic_out.get()
        with contextlib.suppress(websockets.ConnectionClosed):
            await ws.send(frame)


async def _keys_toggle(
    ws, mic: Mic, playback: Playback, quit_evt: asyncio.Event, term: Terminal
) -> None:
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
            elif ch in PERMISSION_KEYS:
                frame = term.permission_frame(ch)
                if frame is None:
                    print("[现在没有在等授权的请求]")
                else:
                    await ws.send(json.dumps(frame))
                    print(f"[权限 {frame['decision']}]")
            elif ch in HOTKEYS:
                frame = term.digit_frame(ch)
                await ws.send(json.dumps(frame))
                print(f"[选项 {ch}]" if frame["type"] == "answer" else f"[热键 {ch}]")
    finally:
        loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        quit_evt.set()


async def _keys_hold(
    ws, mic: Mic, playback: Playback, quit_evt: asyncio.Event, term: Terminal
) -> None:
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
            if ch in PERMISSION_KEYS:
                frame = term.permission_frame(ch)
                if frame is not None:
                    send(frame)
                    print(f"[权限 {frame['decision']}]")
            elif ch in HOTKEYS:
                send(term.digit_frame(ch))
                print(f"[按键 {ch}]")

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

    term = Terminal()
    # 选会话。默认 latest —— "接着刚才那件事聊"，和电话入口的默认一致。
    # after_seq 是断线重连补齐用的游标；头一次连是 0，整段拉下来。
    open_frame = {
        "type": "session_open",
        "session_id": args.session,
        "after_seq": args.after_seq,
    }
    if args.workdir:
        open_frame["workdir"] = os.path.expanduser(args.workdir)
    await ws.send(json.dumps(open_frame))
    print(
        "已握手。"
        + ("按住说话（hold）模式。" if args.hold else "空格开始/结束说话，")
        + "y/n/a 答授权，数字键选项或热键，q 退出。"
    )

    playback = Playback()
    mic_out: asyncio.Queue[bytes] = asyncio.Queue()
    mic = Mic(loop, mic_out)
    playback.start()
    mic.start()

    keys = _keys_hold if args.hold else _keys_toggle
    tasks = [
        asyncio.create_task(_receiver(ws, playback, term), name="receiver"),
        asyncio.create_task(_mic_pump(ws, mic_out), name="mic-pump"),
        asyncio.create_task(keys(ws, mic, playback, quit_evt, term), name="keys"),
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
    parser.add_argument(
        "--session",
        default="latest",
        help="进哪个 agent 会话：new / latest / 具体的会话 id（默认 %(default)s）",
    )
    parser.add_argument(
        "--workdir", default="", help="--session new 时用的项目目录，不填就用当前项目"
    )
    parser.add_argument(
        "--after-seq",
        type=int,
        default=0,
        dest="after_seq",
        help="只补这个 seq 之后的 transcript（模拟断线重连）",
    )
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
