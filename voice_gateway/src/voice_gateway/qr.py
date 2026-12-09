# SPDX-License-Identifier: AGPL-3.0-only
"""一个很小的二维码编码器，只为在终端里画配对码（2026-12-09，``python -m voice_gateway.pair``）。

**为什么自己写而不是加依赖**：要的只是「一段不到三百字节的文本 → 一个黑白方阵」。按 ISO/IEC 18004
自己实现是两百来行纯 Python，没有二进制轮子、三个系统上一样；换成第三方包（qrcode、segno）是为这
一个命令给网关添一个运行时依赖。实现只做用得上的部分：

- 字节模式（配对链接是 ASCII）；纠错等级 L / M；版本 1–40 自动选最小的；
- 八种掩码按标准的四条罚分规则选最优。

不做数字 / 字母数字 / 汉字模式、Q / H 等级、ECI、结构化追加、微型码。

正确性靠单测：格式信息、版本信息、里德-所罗门校验有标准里的已知答案；整张码有和另一个独立实现
（segno）逐格对过的样本（生成方法见 ``tests/test_qr.py``）。
"""

from __future__ import annotations

from dataclasses import dataclass

# 每个版本、每个纠错等级：每块的纠错码字数、块数（ISO/IEC 18004 表 9）。下标 0 不用。
_ECC_PER_BLOCK = {
    "L": (-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28,
          28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
    "M": (-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26,
          26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28),
}
_NUM_BLOCKS = {
    "L": (-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8,
          8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25),
    "M": (-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16,
          17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49),
}
# 格式信息里纠错等级的两位。
_FORMAT_BITS = {"L": 1, "M": 0}

MIN_VERSION, MAX_VERSION = 1, 40


class DataTooLong(ValueError):
    """内容装不进最大的版本。"""


@dataclass(frozen=True, slots=True)
class QRCode:
    """一张码。``modules[y][x]`` 为真 = 深色格。不含四周的留白。"""

    version: int
    level: str
    mask: int
    modules: tuple[tuple[bool, ...], ...]

    @property
    def size(self) -> int:
        return len(self.modules)


# ── 容量 ────────────────────────────────────────────────


def _raw_data_modules(version: int) -> int:
    result = (16 * version + 128) * version + 64
    if version >= 2:
        num_align = version // 7 + 2
        result -= (25 * num_align - 10) * num_align - 55
        if version >= 7:
            result -= 36
    return result


def data_codewords(version: int, level: str) -> int:
    return _raw_data_modules(version) // 8 - _ECC_PER_BLOCK[level][version] * _NUM_BLOCKS[level][version]


def _count_bits(version: int) -> int:
    return 8 if version <= 9 else 16


def byte_capacity(version: int, level: str) -> int:
    """这个版本在字节模式下最多放多少字节。"""
    return (data_codewords(version, level) * 8 - 4 - _count_bits(version)) // 8


def pick_version(length: int, level: str) -> int:
    for version in range(MIN_VERSION, MAX_VERSION + 1):
        if length <= byte_capacity(version, level):
            return version
    raise DataTooLong(f"{length} bytes do not fit in a QR code at level {level}")


# ── 里德-所罗门（GF(2^8)，本原多项式 0x11D）─────────────


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def rs_divisor(degree: int) -> list[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def rs_remainder(data: list[int] | bytes, divisor: list[int]) -> list[int]:
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


# ── 数据码字 ────────────────────────────────────────────


def _data_bytes(payload: bytes, version: int, level: str) -> list[int]:
    capacity_bits = data_codewords(version, level) * 8
    bits: list[int] = []

    def put(value: int, count: int) -> None:
        bits.extend((value >> i) & 1 for i in range(count - 1, -1, -1))

    put(0b0100, 4)  # 字节模式
    put(len(payload), _count_bits(version))
    for b in payload:
        put(b, 8)
    put(0, min(4, capacity_bits - len(bits)))  # 终止符
    put(0, -len(bits) % 8)
    pad = 0xEC
    while len(bits) < capacity_bits:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    return [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]


def _with_ecc(data: list[int], version: int, level: str) -> list[int]:
    """分块、每块算纠错码字、交错排开。"""
    num_blocks = _NUM_BLOCKS[level][version]
    block_ecc = _ECC_PER_BLOCK[level][version]
    raw = _raw_data_modules(version) // 8
    num_short = num_blocks - raw % num_blocks
    short_len = raw // num_blocks
    divisor = rs_divisor(block_ecc)
    blocks: list[list[int]] = []
    k = 0
    for i in range(num_blocks):
        size = short_len - block_ecc + (0 if i < num_short else 1)
        chunk = data[k:k + size]
        k += size
        ecc = rs_remainder(chunk, divisor)
        if i < num_short:
            chunk = chunk + [0]  # 占位，交错时跳过
        blocks.append(chunk + ecc)
    out: list[int] = []
    for i in range(len(blocks[0])):
        for j, block in enumerate(blocks):
            if i != short_len - block_ecc or j >= num_short:
                out.append(block[i])
    return out


# ── 画方阵 ──────────────────────────────────────────────


def alignment_positions(version: int) -> list[int]:
    if version == 1:
        return []
    size = version * 4 + 17
    num = version // 7 + 2
    step = 26 if version == 32 else (version * 4 + num * 2 + 1) // (num * 2 - 2) * 2
    return [6] + [size - 7 - i * step for i in range(num - 1)][::-1]


def format_bits(level: str, mask: int) -> int:
    """15 位格式信息（BCH(15,5) + 掩码 0x5412）。"""
    data = _FORMAT_BITS[level] << 3 | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return (data << 10 | rem) ^ 0x5412


def version_bits(version: int) -> int:
    """18 位版本信息（BCH(18,6)），版本 7 起才有。"""
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return version << 12 | rem


_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


class _Canvas:
    def __init__(self, version: int, level: str) -> None:
        self.version = version
        self.level = level
        self.size = size = version * 4 + 17
        self.modules = [[False] * size for _ in range(size)]
        self.function = [[False] * size for _ in range(size)]
        self._function_patterns()

    def _set(self, x: int, y: int, dark: bool) -> None:
        self.modules[y][x] = dark
        self.function[y][x] = True

    def _function_patterns(self) -> None:
        size = self.size
        for i in range(size):  # 定时图形
            self._set(6, i, i % 2 == 0)
            self._set(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):  # 三个定位图形（连同一圈分隔）
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < size and 0 <= y < size:
                        self._set(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        positions = alignment_positions(self.version)
        last = len(positions) - 1
        for i, cy in enumerate(positions):  # 校正图形，避开三个角
            for j, cx in enumerate(positions):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self._set(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
        self.draw_format(0)  # 先占位，选好掩码再重画
        if self.version >= 7:
            bits = version_bits(self.version)
            for i in range(18):
                dark = (bits >> i) & 1 == 1
                a, b = size - 11 + i % 3, i // 3
                self._set(a, b, dark)
                self._set(b, a, dark)

    def draw_format(self, mask: int) -> None:
        size = self.size
        bits = format_bits(self.level, mask)

        def bit(i: int) -> bool:
            return (bits >> i) & 1 == 1

        for i in range(6):
            self._set(8, i, bit(i))
        self._set(8, 7, bit(6))
        self._set(8, 8, bit(7))
        self._set(7, 8, bit(8))
        for i in range(9, 15):
            self._set(14 - i, 8, bit(i))
        for i in range(8):
            self._set(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self._set(8, size - 15 + i, bit(i))
        self._set(8, size - 8, True)  # 固定的深色格

    def draw_codewords(self, data: list[int]) -> None:
        size = self.size
        i = 0
        total = len(data) * 8
        right = size - 1
        while right >= 1:  # 从右下角起，两列一组蛇形往左
            if right == 6:
                right = 5
            for vert in range(size):
                for j in range(2):
                    x = right - j
                    upward = (right + 1) & 2 == 0
                    y = size - 1 - vert if upward else vert
                    if not self.function[y][x] and i < total:
                        self.modules[y][x] = (data[i >> 3] >> (7 - (i & 7))) & 1 == 1
                        i += 1
            right -= 2

    def apply_mask(self, mask: int) -> None:
        """异或一遍；再调一次同一个掩码就撤销。"""
        fn = _MASKS[mask]
        for y in range(self.size):
            row, func = self.modules[y], self.function[y]
            for x in range(self.size):
                if not func[x] and fn(x, y):
                    row[x] = not row[x]

    # ── 罚分 ──

    def penalty(self) -> int:
        size, m = self.size, self.modules
        result = 0
        lines = [list(row) for row in m] + [[m[y][x] for y in range(size)] for x in range(size)]
        for line in lines:
            # 规则 1：同色连续 5 格以上。
            run, color = 0, None
            for cell in line:
                if cell == color:
                    run += 1
                    if run == 5:
                        result += 3
                    elif run > 5:
                        result += 1
                else:
                    color, run = cell, 1
            # 规则 3：像定位图形的 1:1:3:1:1，一侧有 4 格浅色（边界之外算浅色）。
            padded = [False] * 4 + line + [False] * 4
            for i in range(len(padded) - 10):
                window = padded[i:i + 11]
                if window == _FINDER_A or window == _FINDER_B:
                    result += 40
        # 规则 2：2×2 同色块。
        for y in range(size - 1):
            for x in range(size - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    result += 3
        # 规则 4：深色比例偏离 50%。
        dark = sum(cell for row in m for cell in row)
        total = size * size
        k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
        result += k * 10
        return result


_FINDER_A = [True, False, True, True, True, False, True, False, False, False, False]
_FINDER_B = _FINDER_A[::-1]


def encode(data: str | bytes, *, level: str = "M", mask: int | None = None) -> QRCode:
    """把 ``data`` 编成一张码。``mask`` 不给就按罚分选最优的（测试里可以指定）。"""
    if level not in _FORMAT_BITS:
        raise ValueError("level must be 'L' or 'M'")
    payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    version = pick_version(len(payload), level)
    canvas = _Canvas(version, level)
    canvas.draw_codewords(_with_ecc(_data_bytes(payload, version, level), version, level))
    if mask is None:
        best = -1
        for candidate in range(8):
            canvas.apply_mask(candidate)
            canvas.draw_format(candidate)
            score = canvas.penalty()
            if best < 0 or score < lowest:
                best, lowest = candidate, score
            canvas.apply_mask(candidate)
        mask = best
    elif not 0 <= mask <= 7:
        raise ValueError("mask must be 0..7")
    canvas.apply_mask(mask)
    canvas.draw_format(mask)
    return QRCode(version, level, mask, tuple(tuple(row) for row in canvas.modules))


# ── 画到终端 ────────────────────────────────────────────

QUIET_ZONE = 4
STYLE_ANSI = "ansi"
STYLE_BLOCKS = "blocks"
STYLE_ASCII = "ascii"
_RESET = "\x1b[0m"
# 黑字、亮白底：不管终端是什么配色，码都是「白底黑格」。
_BLACK_ON_WHITE = "\x1b[30;107m"


def render(code: QRCode, style: str = STYLE_BLOCKS, *, invert: bool = False, quiet: int = QUIET_ZONE) -> str:
    """画成多行文本。

    - ``ansi``：半高方块 + 颜色转义，强制白底黑格（终端认颜色转义时用，和配色无关）；
    - ``blocks``：只用半高方块、不带颜色。默认按**深色背景**的终端画（浅色格用前景色画出来）；
      浅色背景的终端传 ``invert=True``；
    - ``ascii``：每格两个字符（``##`` / 空格），给什么都显示不了的终端。同样按深色背景，``invert`` 反过来。
    """
    size = code.size
    span = size + 2 * quiet

    def dark(x: int, y: int) -> bool:
        x, y = x - quiet, y - quiet
        return 0 <= x < size and 0 <= y < size and code.modules[y][x]

    lines: list[str] = []
    if style == STYLE_ASCII:
        for y in range(span):
            # 深色背景：浅色格画成 ##。
            lines.append("".join("##" if dark(x, y) == invert else "  " for x in range(span)))
        return "\n".join(lines)
    for y in range(0, span, 2):
        row = []
        for x in range(span):
            top, bottom = dark(x, y), (dark(x, y + 1) if y + 1 < span else False)
            if style == STYLE_ANSI:
                ink_top, ink_bottom = top, bottom  # 黑色前景画深色格
            else:
                ink_top, ink_bottom = (top, bottom) if invert else (not top, not bottom)
                if y + 1 >= span and not invert:
                    ink_bottom = False
            row.append({(True, True): "█", (True, False): "▀", (False, True): "▄", (False, False): " "}[
                (ink_top, ink_bottom)
            ])
        text = "".join(row)
        lines.append(f"{_BLACK_ON_WHITE}{text}{_RESET}" if style == STYLE_ANSI else text)
    return "\n".join(lines)


__all__ = [
    "DataTooLong",
    "QRCode",
    "STYLE_ANSI",
    "STYLE_ASCII",
    "STYLE_BLOCKS",
    "byte_capacity",
    "encode",
    "format_bits",
    "pick_version",
    "render",
    "version_bits",
]
