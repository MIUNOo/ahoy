# SPDX-License-Identifier: AGPL-3.0-only
"""Check that the launcher's pairing page shows the right code (used by the installer smoke test).

    python windows/check-pairing-page.py <settings folder>

Reads the page the launcher wrote (``run\\pairing.html``) and the settings (``.env``), builds the
pairing link the phone expects (``speech2agent://pair?v=1&host=...&port=...&token=...``) for the
address shown on the page, encodes it with the repository's QR encoder, and compares that square by
square with the code drawn on the page. Also checks that the secret is not on the page as text.

When the remote service runs, the code also carries its endpoint id; a page that was written before
the service was up carries none, which is accepted and said.

Prints the address and the size of the code, never the secret. Run it with the bundled Python.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from dotenv import dotenv_values

from ahoy_launcher import pairpage, remote
from ahoy_launcher.paths import Paths
from voice_gateway import pair, qr


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    root = Path(argv[0])
    page_path = root / "run" / "pairing.html"
    if not page_path.is_file():
        print(f"no pairing page at {page_path}")
        return 1
    page = page_path.read_text(encoding="utf-8")
    values = dotenv_values(root / ".env", encoding="utf-8")
    token = (values.get("WS_AUTH_TOKEN") or "").strip()
    if len(token) < 32:
        print("WS_AUTH_TOKEN in the settings is missing or short")
        return 1
    if token in page:
        print("the secret appears on the page as text")
        return 1
    shown = re.search(r"This computer: <code>([^<:]+):(\d+)</code>", page)
    if not shown:
        print("the page does not show the computer's address")
        return 1
    host, port = shown.group(1), int(shown.group(2))
    if pair.host_kind(host) is None:
        print(f"the phone would not accept the address {host}")
        return 1
    if port != int(values.get("WS_PORT") or pair.DEFAULT_PORT):
        print(f"the page shows port {port}, the settings say otherwise")
        return 1
    found = remote.peer(Paths(root))
    link = pair.PairingLink(host, port, token)
    if not link.url.startswith("speech2agent://pair?v=1&host="):
        print("unexpected link format")
        return 1
    path = re.search(r'<path fill="#000000" d="([^"]*)"', page)
    drawn = set()
    for x, y, width in re.findall(r"M(\d+) (\d+)h(\d+)v1h-\d+z", path.group(1) if path else ""):
        for offset in range(int(width)):
            drawn.add((int(x) + offset - pairpage.QUIET, int(y) - pairpage.QUIET))

    def squares(candidate: pair.PairingLink) -> tuple[qr.QRCode, set]:
        code = qr.encode(candidate.url, level="M")
        return code, {(x, y) for y, row in enumerate(code.modules) for x, dark in enumerate(row) if dark}

    code, expected = squares(link)
    remote_words = "without the remote service"
    if found and drawn != expected:
        code, expected = squares(pair.PairingLink(host, port, token, found.endpoint_id, found.relay_url))
        remote_words = "with the remote service"
    if drawn != expected:
        print(f"the code on the page is not the code for this link ({len(drawn)} vs {len(expected)} dark squares)")
        return 1
    print(
        f"pairing page ok: {pair.redacted(link.url)} drawn as a QR code {remote_words} "
        f"(version {code.version}, {code.size}x{code.size}, {len(expected)} dark squares)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
