# SPDX-License-Identifier: AGPL-3.0-only
"""终端里画配对码用的二维码编码器（2026-12-09，qr.py）。

没有解码器可依赖，所以正确性分三层钉：

1. 标准里有已知答案的零件：格式信息、版本信息、里德-所罗门校验、容量表；
2. 结构不变量：三个定位图形、定时图形、固定深色格、格式信息读得回来；
3. 整张码的指纹：下面几条样本的方阵，写这个模块时逐格和另一个独立实现（segno 1.6.6，40 个版本 ×
   L/M × 8 种掩码，共 2560 张；它在终止符后多补一个 0 字节，对比时照着补了）对过，并用 macOS 的
   CoreImage 实际解码过（解出来的文本和输入一字不差）。指纹变了 = 编码结果变了，要重新对一遍。
"""

from __future__ import annotations

import hashlib

import pytest

from voice_gateway import qr

PAIR_LINK = "speech2agent://pair?v=1&host=your-mac.local&port=8092&token=t"
LAN_LINK = "speech2agent://pair?v=1&host=192.168.1.20&port=8092&token=dummy-token-for-tests-0123456789abcdefghij"


def fingerprint(code: qr.QRCode) -> str:
    bits = "".join("1" if m else "0" for row in code.modules for m in row)
    return hashlib.sha256(bits.encode()).hexdigest()


class TestKnownAnswers:
    def test_format_information(self):
        # ISO/IEC 18004 附录 C 的例子：纠错等级 M、掩码 101 → 100000011001110。
        assert qr.format_bits("M", 5) == 0b100000011001110
        assert qr.format_bits("L", 0) == 0b111011111000100
        assert qr.format_bits("M", 0) == 0b101010000010010

    def test_version_information(self):
        # 附录 D：版本 7 → 000111110010010100。
        assert qr.version_bits(7) == 0b000111110010010100
        assert qr.version_bits(40) == 0b101000110001101001

    def test_reed_solomon(self):
        # 「HELLO WORLD」1-M 的 16 个数据码字 → 10 个纠错码字（各家教程里的同一个例子）。
        data = [32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17]
        assert qr.rs_remainder(data, qr.rs_divisor(10)) == [196, 35, 39, 119, 235, 215, 231, 226, 93, 23]

    @pytest.mark.parametrize("version,level,capacity", [
        (1, "L", 17), (1, "M", 14), (2, "L", 32), (5, "M", 84), (6, "M", 106), (9, "L", 230), (10, "L", 271),
        (10, "M", 213), (20, "M", 666), (27, "L", 1465), (40, "L", 2953), (40, "M", 2331),
    ])
    def test_byte_capacity_table(self, version, level, capacity):
        assert qr.byte_capacity(version, level) == capacity

    def test_alignment_positions(self):
        assert qr.alignment_positions(1) == []
        assert qr.alignment_positions(2) == [6, 18]
        assert qr.alignment_positions(7) == [6, 22, 38]
        assert qr.alignment_positions(32) == [6, 34, 60, 86, 112, 138]
        assert qr.alignment_positions(40) == [6, 30, 58, 86, 114, 142, 170]


class TestEncode:
    def test_smallest_version_that_fits(self):
        assert qr.encode("A" * 14, level="M").version == 1
        assert qr.encode("A" * 15, level="M").version == 2
        assert qr.encode(PAIR_LINK).version == 4
        assert qr.encode(LAN_LINK).version == 6
        with pytest.raises(qr.DataTooLong):
            qr.encode("x" * 2954, level="L")

    def test_whole_symbol_for_one_byte(self):
        code = qr.encode("A", level="L")
        assert (code.version, code.mask, code.size) == (1, 0, 21)
        assert ["".join("#" if m else "." for m in row) for row in code.modules] == [
            "#######..#.##.#######",
            "#.....#..###..#.....#",
            "#.###.#.##.##.#.###.#",
            "#.###.#..#.#..#.###.#",
            "#.###.#...#.#.#.###.#",
            "#.....#.....#.#.....#",
            "#######.#.#.#.#######",
            "........##.##........",
            "###.########.##...#..",
            "#.##....#.....#...##.",
            ".#.####..##.#...#...#",
            ".#.##...##....#...#..",
            "..##.##.#...#.#.#.#.#",
            "........#..#.#.#.#.#.",
            "#######.#.##.###.####",
            "#.....#.######.###...",
            "#.###.#.##.#.###.##.#",
            "#.###.#..##...#...##.",
            "#.###.#.##..#...#...#",
            "#.....#.#.....#...##.",
            "#######.###.#.#.#.###",
        ]

    @pytest.mark.parametrize("text,level,version,mask,digest", [
        ("A", "L", 1, 0, "c70a942b285013ce4027462da7f97dc513d00d26993a78f263b6ca02f4d7ac09"),
        (PAIR_LINK, "M", 4, 2, "358c927b576dc0c7c918d62aeabab7c45545fa41701d3d3031eddeb8e397b9b4"),
        (LAN_LINK, "M", 6, 2, "ae811e8dc1e7f6044698304814c4c767cc41c751c6cf528d08ffe7945a70c10e"),
        ("x" * 400, "L", 13, 2, "47a3a20093314eb023ed2757ddd72db889792a475f05c2b1fe1dd27ece183a70"),
    ])
    def test_fingerprints(self, text, level, version, mask, digest):
        code = qr.encode(text, level=level)
        assert (code.version, code.mask) == (version, mask)
        assert fingerprint(code) == digest

    def test_str_and_utf8_bytes_agree(self):
        assert qr.encode("配对").modules == qr.encode("配对".encode("utf-8")).modules

    def test_bad_arguments(self):
        with pytest.raises(ValueError):
            qr.encode("x", level="H")
        with pytest.raises(ValueError):
            qr.encode("x", mask=8)

    @pytest.mark.parametrize("text", ["A", PAIR_LINK, LAN_LINK, "x" * 400, "y" * 1500])
    @pytest.mark.parametrize("level", ["L", "M"])
    def test_structure(self, text, level):
        code = qr.encode(text, level=level)
        n, m = code.size, code.modules
        assert n == code.version * 4 + 17 and all(len(row) == n for row in m)
        finder = ["#######", "#.....#", "#.###.#", "#.###.#", "#.###.#", "#.....#", "#######"]
        for ox, oy in ((0, 0), (n - 7, 0), (0, n - 7)):
            got = ["".join("#" if m[oy + y][ox + x] else "." for x in range(7)) for y in range(7)]
            assert got == finder
        # 分隔带是浅色的。
        assert not any(m[7][x] for x in range(8)) and not any(m[y][7] for y in range(8))
        # 定时图形深浅相间；固定的深色格。
        assert all(m[6][i] == (i % 2 == 0) for i in range(8, n - 8))
        assert all(m[i][6] == (i % 2 == 0) for i in range(8, n - 8))
        assert m[n - 8][8]
        # 两份格式信息一样，而且就是这个等级 + 掩码的那 15 位。
        first = [m[i][8] for i in range(6)] + [m[7][8], m[8][8], m[8][7]] + [m[8][14 - i] for i in range(9, 15)]
        second = [m[8][n - 1 - i] for i in range(8)] + [m[n - 15 + i][8] for i in range(8, 15)]
        want = qr.format_bits(level, code.mask)
        assert first == second == [(want >> i) & 1 == 1 for i in range(15)]

    def test_every_mask_is_available_and_differs(self):
        seen = {qr.encode(PAIR_LINK, mask=k).modules for k in range(8)}
        assert len(seen) == 8
        assert qr.encode(PAIR_LINK).modules in seen


class TestRender:
    def test_blocks_have_a_quiet_zone_and_square_shape(self):
        code = qr.encode("A", level="L")
        lines = qr.render(code, qr.STYLE_BLOCKS).splitlines()
        span = code.size + 2 * qr.QUIET_ZONE
        assert len(lines) == (span + 1) // 2 and all(len(line) == span for line in lines)
        # 深色背景的终端：留白（浅色）用前景色画满。
        assert set(lines[0]) == {"█"} and lines[2].startswith("████") and lines[2].endswith("████")
        assert set("".join(lines)) <= set("█▀▄ ")

    def test_invert_swaps_ink(self):
        code = qr.encode("A", level="L")
        normal = qr.render(code, qr.STYLE_BLOCKS).splitlines()
        inverted = qr.render(code, qr.STYLE_BLOCKS, invert=True).splitlines()
        assert set(inverted[0]) == {" "}
        swap = {"█": " ", " ": "█", "▀": "▄", "▄": "▀"}
        # 最后一行只有上半格有内容（总行数是奇数），不参与对换。
        assert ["".join(swap[c] for c in line) for line in normal[:-1]] == inverted[:-1]

    def test_ansi_forces_black_on_white(self):
        code = qr.encode("A", level="L")
        lines = qr.render(code, qr.STYLE_ANSI).splitlines()
        assert all(line.startswith("\x1b[30;107m") and line.endswith("\x1b[0m") for line in lines)
        assert set(lines[0][len("\x1b[30;107m"):-len("\x1b[0m")]) == {" "}, "留白是白底、没有墨"

    def test_ascii_uses_two_characters_per_module(self):
        code = qr.encode("A", level="L")
        lines = qr.render(code, qr.STYLE_ASCII).splitlines()
        span = code.size + 2 * qr.QUIET_ZONE
        assert len(lines) == span and all(len(line) == 2 * span for line in lines)
        assert set("".join(lines)) == {"#", " "}
        # 左上角定位图形的第一格是深色：深色背景下不画（空格）；留白画成 ##。
        q = qr.QUIET_ZONE
        assert lines[q][2 * q:2 * q + 2] == "  " and lines[0][:2] == "##"
        assert "\x1b" not in "".join(lines)
