# SPDX-License-Identifier: AGPL-3.0-only
"""agent 发给用户的图片（2026-11-01，``docs/2026-11-01-发图片.md`` 下半篇）。

用户在手机上，看不到 Mac 屏幕。agent 截了个图、画了张图表、生成了个界面，用户
本来只能听它「描述」。现在两条路把图送到手机上：

1. **显式**：给 agent 一个进程内的 MCP 工具 ``send_image_to_user(path, caption?)``
   （见 :func:`build_image_tool`），它觉得「这张图值得给用户看」时自己调。
2. **自动**：这一轮里 agent 自己碰过的图片文件也送过去——
   ``Read`` 了一张图（它在看的东西用户多半也想看）、``Write`` / ``Bash`` 的入参里
   提到一个图片路径、工具跑完之后那个文件存在而且是**这一轮开始之后**才改过的
   （``screencapture x.png``、画图脚本输出的 ``chart.png``）。见
   :meth:`AgentImageSender.candidates`。

两条路最后都走 :meth:`AgentImageSender.send`：校验 → 转成 JPEG（长边 ≤1568、去掉
EXIF/GPS、按方向转正）→ 落盘到会话的图片目录、``session_images`` 里记成
``source='agent'``（**永远不会出现在用户的「待发」托盘里**，也不会被当成用户的图
再喂回给模型）→ 推一条 transcript 事件 ``agent_image``。

**为什么用 sips 而不是 Pillow**：task-server 不装图像库（上一轮只收客户端做好的
JPEG）。它只跑在 Mac 上（LaunchAgent），``/usr/bin/sips`` 系统自带，HEIC / PNG /
GIF / WebP / JPEG 都能解。但 sips 转出来的 JPEG **原样带着 EXIF**（实测：GPS、
机型都在，方向标签也在、像素没转），所以转完还要：读 EXIF 方向 → 用 sips 把像素
转正 → 自己把 APP1（EXIF/XMP）、APP13（IPTC）、COM 段剥掉（:func:`strip_metadata`）。

**边界**（防刷屏、防乱读）：

- 每轮最多 :data:`MAX_AGENT_IMAGES_PER_TASK` 张（显式 + 自动合计）。
- 同一个文件（路径 + 修改时间 + 大小）一轮只发一次——Read 两次、Read 完又显式发，
  都只算一张。
- 源文件 ≤ :data:`MAX_SOURCE_BYTES`，必须是普通文件、魔数对得上图片格式。
- 路径先 ``resolve()`` 再查：必须落在目录白名单或系统临时目录里（符号链接指出去的
  不算）；命中敏感文件规则的不发。
- 自动那条只看 agent 自己工具调用的入参里**点名**的路径，不扫目录。
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from .i18n import is_en, localize_detail
from .images import ImageRejected, StoredImage
from .policy import contains

log = structlog.get_logger(__name__)

# 每轮最多发几张（显式 + 自动合计）。再多就是刷屏了。
MAX_AGENT_IMAGES_PER_TASK = 6
# 源文件上限。截图几 MB、相机原片十几 MB；再大的多半不是给人看的图。
MAX_SOURCE_BYTES = 20 * 1024 * 1024
# 和客户端 ImagePrep 一样：长边 1568（Claude 看图的建议上限，手机上看也足够清楚）。
LONG_EDGE = 1568
THUMB_EDGE = 320
JPEG_QUALITY = 80
# 转完的原图上限（和用户发的那条路一致，网关单帧装得下）。
MAX_OUTPUT_BYTES = 3 * 1024 * 1024
# 一次 sips 最多等这么久（几千万像素的 HEIC 也就一两秒）。
SIPS_TIMEOUT = 30.0
# 文件修改时间比这一轮开始早这么多以内也算「这一轮产生的」（文件系统时间精度、时钟抖动）。
MTIME_SLACK_SECONDS = 2.0

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif"})

TOOL_SERVER_NAME = "speech2agent"
TOOL_NAME = "send_image_to_user"
# SDK 里 MCP 工具的全名：``mcp__<服务名>__<工具名>``。进 allowed_tools 的就是它
# ——只放行这一个工具，不是整个 ``mcp__speech2agent``。
TOOL_FULL_NAME = f"mcp__{TOOL_SERVER_NAME}__{TOOL_NAME}"

# 追加到系统提示后面的那一段。只在这个工具真挂上了的时候才加（没有会话的任务
# 不挂工具，提示里提它只会让模型去调一个不存在的工具）。
IMAGE_TOOL_PROMPT_EN = f"""\
- The user is on their phone and can't see this computer's screen. When a picture would help them
  understand the result (a screenshot, a chart, how the interface looks, a generated image), send the
  image file with {TOOL_FULL_NAME} and one short line of explanation. Don't send unrelated or repeated
  images; at most {MAX_AGENT_IMAGES_PER_TASK} per turn. Images you looked at with Read and images made
  in this turn are sent to the user automatically, so don't send those again.
"""

IMAGE_TOOL_PROMPT = f"""\
- 用户在手机上，看不到这台 Mac 的屏幕。当一张图能帮用户理解结果时（截图、图表、
  界面效果、生成的图片），用 {TOOL_FULL_NAME} 把图片文件发给用户，附一句简短说明；
  不要发无关或重复的图，一轮最多 {MAX_AGENT_IMAGES_PER_TASK} 张。你用 Read 看过的图片
  和这一轮新生成的图片会自动发给用户，不用再发一次。
"""


def sniff_image(head: bytes) -> str | None:
    """按魔数认图片格式。认不出返回 None（扩展名是 .png 的文本文件也算认不出）。"""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in (
        b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1",
    ):
        return "heic"
    return None


def _jpeg_segments(data: bytes) -> Iterable[tuple[int, int, int]]:
    """逐个 JPEG 标记段：``(marker, 段起点, 段终点)``，到 SOS（压缩数据开始）为止。"""
    if not data.startswith(b"\xff\xd8"):
        return
    pos = 2
    n = len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            return
        marker = data[pos + 1]
        if marker == 0xFF:  # 填充字节
            pos += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            yield marker, pos, pos + 2
            pos += 2
            continue
        (length,) = struct.unpack(">H", data[pos + 2 : pos + 4])
        end = pos + 2 + length
        if length < 2 or end > n:
            return
        yield marker, pos, end
        if marker == 0xDA:  # SOS：后面是压缩数据，不再是段
            return
        pos = end


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """从 SOF 段读宽高（存的是像素方向，不管 EXIF 方向）。"""
    for marker, start, _end in _jpeg_segments(data):
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height, width = struct.unpack(">HH", data[start + 5 : start + 9])
            return width, height
    return None


def exif_orientation(data: bytes) -> int:
    """JPEG 里 EXIF 的方向标签（1–8），没有就是 1。"""
    for marker, start, end in _jpeg_segments(data):
        if marker != 0xE1:
            continue
        body = data[start + 4 : end]
        if not body.startswith(b"Exif\x00\x00"):
            continue
        tiff = body[6:]
        if len(tiff) < 8:
            return 1
        endian = {b"II": "<", b"MM": ">"}.get(tiff[:2])
        if endian is None:
            return 1
        try:
            (ifd,) = struct.unpack(endian + "I", tiff[4:8])
            (count,) = struct.unpack(endian + "H", tiff[ifd : ifd + 2])
            for i in range(count):
                entry = tiff[ifd + 2 + i * 12 : ifd + 14 + i * 12]
                tag, _typ, _cnt = struct.unpack(endian + "HHI", entry[:8])
                if tag == 0x0112:
                    (value,) = struct.unpack(endian + "H", entry[8:10])
                    return value if 1 <= value <= 8 else 1
        except struct.error:
            return 1
        return 1
    return 1


# 要剥掉的段：APP1（EXIF / XMP，GPS 和机型在这里）、APP3–APP15（厂商私货、IPTC 在
# APP13）、COM（注释）。留下 APP0（JFIF）和 APP2（ICC 色彩配置，去掉颜色会变）。
_STRIP_MARKERS = frozenset({0xE1, *range(0xE3, 0xF0), 0xFE})


def strip_metadata(data: bytes) -> bytes:
    """剥掉 JPEG 里的 EXIF / XMP / IPTC / 注释。不是 JPEG 或结构不对就原样返回。"""
    if not data.startswith(b"\xff\xd8"):
        return data
    out = bytearray(b"\xff\xd8")
    last_end = 2
    for marker, start, end in _jpeg_segments(data):
        if marker == 0xD8:
            continue
        if marker not in _STRIP_MARKERS:
            out += data[start:end]
        last_end = end
        if marker == 0xDA:
            break
    else:
        # 没走到 SOS：结构不对，不冒险
        return data
    out += data[last_end:]
    return bytes(out)


# EXIF 方向 → sips 参数（先转、后翻；sips 的 -r 是顺时针角度）。
_ORIENT_OPS: dict[int, list[str]] = {
    2: ["-f", "horizontal"],
    3: ["-r", "180"],
    4: ["-f", "vertical"],
    5: ["-r", "90", "-f", "horizontal"],
    6: ["-r", "90"],
    7: ["-r", "270", "-f", "horizontal"],
    8: ["-r", "270"],
}


def sips_path() -> str | None:
    return shutil.which("sips") or ("/usr/bin/sips" if Path("/usr/bin/sips").exists() else None)


def _sips(args: list[str]) -> None:
    binary = sips_path()
    if binary is None:
        raise ImageRejected("这台机器上没有 sips，转不了图片")
    try:
        proc = subprocess.run(
            [binary, *args], capture_output=True, timeout=SIPS_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise ImageRejected("图片转换超时") from exc
    if proc.returncode != 0:
        raise ImageRejected("图片转换失败（sips 认不出这张图）")


@dataclass(frozen=True, slots=True)
class ConvertedImage:
    full: bytes
    thumb: bytes
    width: int
    height: int


def convert_image(source: Path) -> ConvertedImage:
    """任意一张图 → 去掉元数据、转正的 JPEG（长边 ≤1568）+ 缩略图（长边 320）。

    同步、会起子进程：调用方放线程里跑。
    """
    with tempfile.TemporaryDirectory(prefix="s2a-img-") as tmp:
        full_path = Path(tmp) / "full.jpg"
        thumb_path = Path(tmp) / "thumb.jpg"
        # 先只转格式：sips 的 -Z 会把小图**放大**到那个边长，得先知道原来多大。
        _sips([
            "-s", "format", "jpeg", "-s", "formatOptions", str(JPEG_QUALITY),
            str(source), "--out", str(full_path),
        ])
        raw = full_path.read_bytes()
        size = jpeg_size(raw)
        if size is not None and max(size) > LONG_EDGE:
            _sips(["-Z", str(LONG_EDGE), str(full_path), "--out", str(full_path)])
            raw = full_path.read_bytes()
        ops = _ORIENT_OPS.get(exif_orientation(raw))
        if ops:
            _sips([*ops, str(full_path), "--out", str(full_path)])
            raw = full_path.read_bytes()
        full = strip_metadata(raw)
        if not full.startswith(b"\xff\xd8\xff"):
            raise ImageRejected("图片转换失败")
        if len(full) > MAX_OUTPUT_BYTES:
            # 噪点极多的图：降质量再来一次
            full_path.write_bytes(full)
            _sips(["-s", "formatOptions", "55", str(full_path), "--out", str(full_path)])
            full = strip_metadata(full_path.read_bytes())
            if len(full) > MAX_OUTPUT_BYTES:
                raise ImageRejected("图片压缩之后还是太大")
        size = jpeg_size(full)
        if size is None or size[0] <= 0 or size[1] <= 0:
            raise ImageRejected("图片转换失败（读不出尺寸）")
        if max(size) > THUMB_EDGE:
            full_path.write_bytes(full)
            _sips(["-Z", str(THUMB_EDGE), str(full_path), "--out", str(thumb_path)])
            thumb = strip_metadata(thumb_path.read_bytes())
        else:
            thumb = full
    return ConvertedImage(full=full, thumb=thumb, width=size[0], height=size[1])


# 存一张 agent 发来的图：``(原图, 缩略图, 宽, 高) -> StoredImage``（executor 实现：
# 起 id、落盘、记 session_images）。
ImageSink = Callable[[bytes, bytes, int, int], StoredImage]
EventSink = Callable[[str, dict[str, Any]], None]


def temp_roots() -> tuple[Path, ...]:
    """系统临时目录。agent 爱把截图丢在 /tmp，这里也算能发的地方。"""
    # Windows 上没有 /tmp（``Path("/tmp")`` 会变成当前盘的 \tmp）：只认系统给的那个。
    roots = {Path(tempfile.gettempdir())} | ({Path("/tmp")} if os.name != "nt" else set())
    out = []
    for root in roots:
        try:
            out.append(root.resolve())
        except OSError:
            continue
    return tuple(out)


# 一个工具入参里像图片路径的片段（Bash 的命令里用）。
_ASSIGN = re.compile(r"^-{1,2}[\w-]+=")


@dataclass
class AgentImageSender:
    """一轮任务里「agent 发图给用户」的全部状态：去重、计数、校验、转换、推事件。"""

    sink: ImageSink
    on_event: EventSink | None
    allowed_roots: tuple[Path, ...]
    workdir: Path
    started_at: float = field(default_factory=time.time)
    # 敏感文件规则（diffs.SensitiveRules），命中的不发。None = 不查。
    is_sensitive: Callable[[str], bool] | None = None
    limit: int = MAX_AGENT_IMAGES_PER_TASK
    # 任务的语言（2026-12-12）：工具回给模型的那几句（也出现在会话记录里）跟着它。
    lang: str = "zh"
    sent: int = 0
    _seen: set[tuple[str, int, int]] = field(default_factory=set)

    # ── 找候选 ────────────────────────────────────────────

    def candidates(self, tool_name: str, tool_input: dict[str, Any]) -> list[tuple[Path, bool]]:
        """一次**成功的**工具调用之后，哪些路径值得看一眼。返回 ``(路径, 要不要查修改时间)``。

        - ``Read`` 一张图：发（不管新旧——它在看的东西用户多半也想看）。
        - ``Write`` 的目标是图片：发（要求这一轮改过）。
        - ``Bash`` 命令里点名的图片路径：发（要求这一轮改过——``ls a.png`` 不算）。
        """
        out: list[tuple[Path, bool]] = []
        if tool_name in ("Read", "Write"):
            path = tool_input.get("file_path")
            if isinstance(path, str) and Path(path).suffix.lower() in IMAGE_SUFFIXES:
                out.append((self._absolute(path, None), tool_name != "Read"))
        elif tool_name == "Bash":
            command = tool_input.get("command")
            if isinstance(command, str):
                cwd = tool_input.get("cwd") if isinstance(tool_input.get("cwd"), str) else None
                for token in _command_paths(command):
                    out.append((self._absolute(token, cwd), True))
        return out

    def _absolute(self, raw: str, cwd: str | None) -> Path:
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute():
            path = Path(cwd or self.workdir) / path
        return path

    async def after_tool(self, tool_name: str, tool_input: dict[str, Any]) -> None:
        """自动那条：工具成功之后调。找不到、不合格的静静跳过（只记日志）。"""
        for path, check_mtime in self.candidates(tool_name, tool_input):
            if self.sent >= self.limit:
                log.info("这一轮发的图到上限了，不再自动发", limit=self.limit)
                return
            try:
                await self.send(path, caption="", check_mtime=check_mtime, origin="auto")
            except ImageRejected as exc:
                log.info("自动发图跳过", name=path.name, reason=str(exc))
            except Exception:  # 发图是锦上添花，不能把这一轮掀翻
                log.warning("自动发图出错", name=path.name, exc_info=True)

    # ── 发 ──────────────────────────────────────────────

    def _check(self, path: Path, *, check_mtime: bool) -> tuple[Path, tuple[str, int, int]]:
        """校验一个路径，返回 (解析后的路径, 去重键)。不合格抛 :class:`ImageRejected`。"""
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ImageRejected("文件不存在") from exc
        roots = self.allowed_roots + temp_roots()
        if not any(contains(root, resolved) for root in roots):
            raise ImageRejected("这个文件不在允许的目录里")
        if self.is_sensitive is not None and (
            self.is_sensitive(str(path)) or self.is_sensitive(str(resolved))
        ):
            raise ImageRejected("这是敏感文件，不发")
        try:
            info = resolved.stat()
        except OSError as exc:
            raise ImageRejected("文件读不了") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ImageRejected("这不是一个普通文件")
        if info.st_size <= 0:
            raise ImageRejected("文件是空的")
        if info.st_size > MAX_SOURCE_BYTES:
            raise ImageRejected(f"图片太大了（超过 {MAX_SOURCE_BYTES // (1024 * 1024)} MB）")
        if check_mtime and info.st_mtime < self.started_at - MTIME_SLACK_SECONDS:
            raise ImageRejected("不是这一轮产生的文件")
        try:
            with resolved.open("rb") as fh:
                head = fh.read(32)
        except OSError as exc:
            raise ImageRejected("文件读不了") from exc
        if sniff_image(head) is None:
            raise ImageRejected("这不是图片（PNG / JPEG / GIF / WebP / HEIC）")
        return resolved, (str(resolved), info.st_mtime_ns, info.st_size)

    async def send(
        self, path: Path, *, caption: str = "", check_mtime: bool = False, origin: str = "tool"
    ) -> tuple[StoredImage | None, str]:
        """发一张。返回 ``(存好的图, 给模型的一句话)``；重复的返回 ``(None, 说明)``。

        不合格抛 :class:`ImageRejected`（``str`` 是给人 / 给模型看的中文）。
        """
        if self.sent >= self.limit:
            raise ImageRejected(f"这一轮已经发了 {self.limit} 张图，不能再发了")
        resolved, key = self._check(path, check_mtime=check_mtime)
        if key in self._seen:
            return None, "这张图这一轮已经发给用户了，不用再发"
        self._seen.add(key)
        self.sent += 1
        try:
            converted = await asyncio.to_thread(convert_image, resolved)
            stored = await asyncio.to_thread(
                self.sink, converted.full, converted.thumb, converted.width, converted.height
            )
        except BaseException:
            self.sent -= 1
            self._seen.discard(key)
            raise
        caption = (caption or "").strip()[:200]
        log.info("agent 发了一张图给用户", image=stored.id, origin=origin,
                 width=stored.width, height=stored.height, bytes=len(converted.full))
        if self.on_event is not None:
            self.on_event(
                "agent_image",
                {
                    "images": [stored.ref()],
                    "caption": caption,
                    "name": resolved.name,
                    "origin": origin,
                },
            )
        return stored, f"已发给用户（{stored.width}×{stored.height}）"


def image_tool_prompt(lang: str = "zh") -> str:
    """追加到系统提示后面的那一段，按任务的语言。"""
    return IMAGE_TOOL_PROMPT_EN if is_en(lang) else IMAGE_TOOL_PROMPT


def _command_paths(command: str) -> list[str]:
    """Bash 命令里像图片路径的那几段（去重保序）。

    ``shlex`` 切不开（引号没配对）就退回按空白切。``--out=x.png``、``-o x.png`` 这类
    都能认出来；重定向 ``> x.png`` 那种 shlex 会切成 ``>``、``x.png`` 两段，也认得。
    """
    try:
        # Windows 上不按 POSIX 规则切：那样会把路径里的反斜杠当转义吃掉。引号留着，下面统一去。
        tokens = shlex.split(command, comments=False, posix=os.name != "nt")
    except ValueError:
        tokens = command.split()
    out: list[str] = []
    for token in tokens:
        token = _ASSIGN.sub("", token).strip("'\"();|&<>")
        if not token or "://" in token or "*" in token:
            continue
        if Path(token).suffix.lower() in IMAGE_SUFFIXES and token not in out:
            out.append(token)
    return out[:MAX_AGENT_IMAGES_PER_TASK]


def build_image_tool(sender: AgentImageSender):
    """``send_image_to_user`` 这个进程内 MCP 工具。返回给 ``ClaudeAgentOptions.mcp_servers``
    的那份配置（``create_sdk_mcp_server`` 的返回值）。"""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    english = is_en(sender.lang)

    @tool(
        TOOL_NAME,
        (
            "Send one image on this computer (a screenshot, a chart, a generated image) to the user's phone. "
            "The user is on their phone and can't see this computer's screen. path is the image file "
            "(PNG, JPEG, GIF, WebP or HEIC); caption is one short line of explanation (optional)."
        ) if english else (
            "把这台 Mac 上的一张图片（截图、图表、生成的图片）发到用户的手机上给他看。"
            "用户在手机上，看不到 Mac 的屏幕。path 是图片文件的路径（PNG / JPEG / GIF / WebP / HEIC），"
            "caption 是一句简短说明（可选）。"
        ),
        {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path of the image file (absolute, or relative to the working folder)"
                    if english else "图片文件的路径（绝对路径或相对工作目录）",
                },
                "caption": {
                    "type": "string",
                    "description": "One line shown to the user with the image (optional)"
                    if english else "给用户看的一句说明，可以不填",
                },
            },
            "required": ["path"],
        },
    )
    async def send_image_to_user(args: dict[str, Any]) -> dict[str, Any]:
        return await handle_tool_call(sender, args)

    return create_sdk_mcp_server(name=TOOL_SERVER_NAME, version="1.0.0", tools=[send_image_to_user])


async def handle_tool_call(sender: AgentImageSender, args: dict[str, Any]) -> dict[str, Any]:
    """工具的本体（拆出来好单测）：回给模型的是 MCP 的 ``{content, is_error}``。"""
    raw = args.get("path") if isinstance(args, dict) else None
    caption = args.get("caption") if isinstance(args, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return _tool_text(localize_detail("没给图片路径（path）", sender.lang), error=True)
    try:
        _stored, message = await sender.send(
            sender._absolute(raw.strip(), None),
            caption=caption if isinstance(caption, str) else "",
            check_mtime=False,
            origin="tool",
        )
    except ImageRejected as exc:
        return _tool_text(localize_detail(f"发不了：{exc}", sender.lang), error=True)
    except Exception:
        log.warning("发图工具出错", exc_info=True)
        return _tool_text(localize_detail("发不了：图片转换失败", sender.lang), error=True)
    return _tool_text(localize_detail(message, sender.lang))


def _tool_text(text: str, *, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        result["is_error"] = True
    return result
