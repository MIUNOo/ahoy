# SPDX-License-Identifier: AGPL-3.0-only
"""The pairing page: the code on it is the pairing link, and the page keeps to itself."""

from __future__ import annotations

import re

from ahoy_launcher import pairpage
from voice_gateway import pair, qr

TOKEN = "s3cret-" + "t" * 36
LINK = pair.PairingLink("192.168.1.20", 8092, TOKEN)


def modules_from_svg(svg: str) -> set[tuple[int, int]]:
    """Read the dark squares back out of the SVG path (without the quiet zone)."""
    path = re.search(r'<path fill="#000000" d="([^"]*)"', svg).group(1)
    cells = set()
    for x, y, width in re.findall(r"M(\d+) (\d+)h(\d+)v1h-\d+z", path):
        for offset in range(int(width)):
            cells.add((int(x) + offset - pairpage.QUIET, int(y) - pairpage.QUIET))
    return cells


def test_the_svg_is_exactly_the_code_for_the_pairing_link():
    code = qr.encode(LINK.url, level="M")
    expected = {(x, y) for y, row in enumerate(code.modules) for x, dark in enumerate(row) if dark}
    assert modules_from_svg(pairpage.svg(code)) == expected
    assert len(expected) == pairpage.dark_modules(code)
    span = code.size + 2 * pairpage.QUIET
    assert f'viewBox="0 0 {span} {span}"' in pairpage.svg(code)


def test_the_page_does_not_show_the_secret_as_text_and_loads_nothing():
    page = pairpage.render(LINK)
    assert TOKEN not in page
    assert "192.168.1.20:8092" in page
    assert "default-src 'none'" in page
    without_namespace = page.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "http://" not in without_namespace and "https://" not in without_namespace
    assert "<script" not in page.lower() and "<img" not in page.lower() and "<link" not in page.lower()
    assert "-LocalPort 8092" in page


def test_write_and_remove(tmp_path):
    target = tmp_path / "run" / "pairing.html"
    written = pairpage.write(target, LINK)
    assert written == target and target.is_file()
    assert modules_from_svg(target.read_text(encoding="utf-8"))
    assert [p.name for p in target.parent.iterdir()] == ["pairing.html"]
    pairpage.remove(target)
    assert not target.exists()
    pairpage.remove(target)  # twice is fine
