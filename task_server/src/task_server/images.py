# SPDX-License-Identifier: AGPL-3.0-only
"""用户发给 agent 的图片（2026-11-01，``docs/2026-11-01-发图片.md``）。

手机 / Mac 上挑了图，先传上来挂在**会话**上（「待发」），等这个会话的下一句话
派活时一起交给模型。这里管三件事：校验、落盘、读回来。元数据（哪张属于哪个会话、
挂没挂到任务上）在 :class:`~task_server.store.TaskStore` 的 ``session_images`` 表。

**为什么存在 task-server 而不是网关**：图片的一生都跟着会话走——派活时要和任务
一起原子地「领走」、跑任务时要读出来交给模型、会话的 transcript 里要能回看。
这三件都在 task-server 手里；放在网关上的话，网关一重启「待发」就丢了，还得再造
一条把文件交给 task-server 的路。网关只做转发（和 diff 一样）。

**文件放哪**：数据库旁边的 ``images/<会话 id>/``（默认 ``data/images/``，整个
``data/`` 不进仓库）。每张两份：``<id>.jpg`` 原图（客户端已经缩到长边 ≤1568、
去掉了 EXIF/GPS）和 ``<id>.thumb.jpg`` 缩略图（客户端做好一起传上来——服务端
不装图像库，Pillow 为这一件事不值得）。

**校验只认 JPEG**：客户端一律转成 JPEG 再传（HEIC / PNG 在手机上就解码重编码了），
所以这里只放行 ``FF D8 FF`` 开头的字节；别的一律拒。这样交给模型时的
``media_type`` 永远是 ``image/jpeg``，不用猜。

**永远不打日志的东西**：图片字节、base64。日志里只有 id、尺寸、字节数。

**寿命**：跟着会话。task-server 没有物理删除会话这条路（归档只是收起来，见
``api.archive_session``），所以图片也一直留着——归档的会话点开照样看得到图。
「待发」里点 ✕ 删掉的那张当场删文件。
"""

from __future__ import annotations

import base64
import binascii
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

# 每个会话最多挂这么多张「待发」（和客户端的选图上限一致）。
MAX_PENDING_IMAGES = 4
# 原图上限（解码后）。客户端缩到 1568 px、JPEG 0.8，常见 200–700 KB；给到 3 MiB
# 是留余量（噪点多的照片），再大就是客户端没缩，拒掉。网关 WS 单帧上限 4 MiB，
# base64 之后 3 MiB → 4 MiB，正好装得下。
MAX_IMAGE_BYTES = 3 * 1024 * 1024
# 缩略图上限。客户端做的是长边 320 px，十几 KB。
MAX_THUMB_BYTES = 256 * 1024
# 宽高合理范围（客户端已经缩过，超过的就是坏数据）。
MAX_DIMENSION = 8192

JPEG_MAGIC = b"\xff\xd8\xff"
MEDIA_TYPE = "image/jpeg"

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ImageRejected(ValueError):
    """传上来的东西不是一张能收的图。``str(exc)`` 是一句给人看的中文。"""


@dataclass(frozen=True, slots=True)
class StoredImage:
    """一张存好的图：交给模型时要的路径 + transcript 里回显要的尺寸。"""

    id: str
    session_id: str
    width: int
    height: int
    path: Path

    def ref(self) -> dict:
        """transcript / WS 帧里的样子：只有 id 和尺寸，**没有字节**。"""
        return {"id": self.id, "width": self.width, "height": self.height}


def new_image_id() -> str:
    return uuid.uuid4().hex[:16]


def is_safe_id(value: str) -> bool:
    """会话 id / 图片 id 会拼进文件路径，只收字母数字和 ``-_``（防 ``../``）。"""
    return bool(_SAFE_ID.match(value or ""))


def decode_jpeg(data_b64: str, *, limit: int, what: str) -> bytes:
    """base64 → 字节，并确认真是 JPEG、没超大小。"""
    if not isinstance(data_b64, str) or not data_b64:
        raise ImageRejected(f"{what}是空的")
    # base64 比原文大 4/3；先按长度挡，免得为一个超大的串白解码一次。
    if len(data_b64) > limit * 4 // 3 + 16:
        raise ImageRejected(f"{what}太大了")
    try:
        raw = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageRejected(f"{what}不是合法的 base64") from exc
    if len(raw) > limit:
        raise ImageRejected(f"{what}太大了")
    if not raw.startswith(JPEG_MAGIC):
        raise ImageRejected(f"{what}不是 JPEG 格式")
    return raw


def check_dimensions(width: object, height: object) -> tuple[int, int]:
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or not (0 < width <= MAX_DIMENSION and 0 < height <= MAX_DIMENSION)
    ):
        raise ImageRejected("图片尺寸不对")
    return width, height


def image_path(root: Path, session_id: str, image_id: str, *, thumb: bool = False) -> Path:
    if not (is_safe_id(session_id) and is_safe_id(image_id)):
        raise ImageRejected("编号不合法")
    return root / session_id / (f"{image_id}.thumb.jpg" if thumb else f"{image_id}.jpg")


def write_image(root: Path, session_id: str, image_id: str, full: bytes, thumb: bytes) -> Path:
    """落盘两份。先写临时文件再改名：进程半路死了不会留下半张图。"""
    path = image_path(root, session_id, image_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    for target, data in ((path, full), (image_path(root, session_id, image_id, thumb=True), thumb)):
        tmp = target.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(target)
    return path


def delete_image(root: Path, session_id: str, image_id: str) -> None:
    for thumb in (False, True):
        try:
            image_path(root, session_id, image_id, thumb=thumb).unlink(missing_ok=True)
        except (OSError, ImageRejected):
            pass


def read_image(root: Path, session_id: str, image_id: str, *, thumb: bool = False) -> bytes | None:
    """读一份回来；文件没了（被人手动清过）返回 None，调用方当 404。"""
    try:
        return image_path(root, session_id, image_id, thumb=thumb).read_bytes()
    except (OSError, ImageRejected):
        return None


def content_blocks(text: str, images: list[StoredImage]) -> tuple[list[dict], list[str]]:
    """交给模型的一条用户消息的 ``content``：先文字、后图片（base64）。

    读不到的图（文件被删了）跳过，返回值第二项是它们的 id，调用方记一条警告。
    """
    blocks: list[dict] = [{"type": "text", "text": text}]
    missing: list[str] = []
    for image in images:
        try:
            raw = image.path.read_bytes()
        except OSError:
            missing.append(image.id)
            continue
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": MEDIA_TYPE,
                    "data": base64.b64encode(raw).decode("ascii"),
                },
            }
        )
    return blocks, missing
