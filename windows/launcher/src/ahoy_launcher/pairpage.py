# SPDX-License-Identifier: AGPL-3.0-only
"""The pairing code as a page in the browser.

A terminal can draw a QR code only as well as its font allows, and the code carries the connection
secret, so it has to scan first time. Here it is drawn as an SVG (sharp at any size) inside a small
HTML page that is written to the settings folder and opened as a **local file**. Nothing is served
over the network, the page loads nothing from anywhere (its content policy forbids it), and the file
is removed when the launcher stops.

The link is the one :mod:`voice_gateway.pair` builds, with the encoder in :mod:`voice_gateway.qr`.
"""

from __future__ import annotations

import contextlib
import html
import os
from pathlib import Path

from voice_gateway import pair, qr

QUIET = 4


def svg(code: qr.QRCode, *, quiet: int = QUIET) -> str:
    """The code as one SVG path, dark squares on white, with the quiet zone around it."""
    span = code.size + 2 * quiet
    parts = []
    for y, row in enumerate(code.modules):
        x = 0
        while x < code.size:
            if row[x]:
                start = x
                while x < code.size and row[x]:
                    x += 1
                parts.append(f"M{start + quiet} {y + quiet}h{x - start}v1h-{x - start}z")
            else:
                x += 1
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {span} {span}" '
        f'shape-rendering="crispEdges" role="img" aria-label="Ahoy pairing code">'
        f'<rect width="{span}" height="{span}" fill="#ffffff"/>'
        f'<path fill="#000000" d="{"".join(parts)}"/></svg>'
    )


def dark_modules(code: qr.QRCode) -> int:
    return sum(1 for row in code.modules for cell in row if cell)


def render(link: pair.PairingLink, *, firewall_port: int | None = None) -> str:
    code = qr.encode(link.url, level="M")
    port = firewall_port or link.port
    address = html.escape(f"{link.host}:{link.port}")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ahoy pairing code</title>
<style>
  body {{ font-family: "Segoe UI", system-ui, sans-serif; background: #f3f4f6; color: #111827; margin: 0; }}
  main {{ max-width: 34rem; margin: 2rem auto; padding: 1.5rem 2rem; background: #ffffff; border-radius: 12px; }}
  h1 {{ font-size: 1.4rem; margin: 0 0 .5rem; }}
  .code {{ width: min(26rem, 90vw); margin: 1rem auto; display: block; }}
  .code svg {{ width: 100%; height: auto; display: block; }}
  .warn {{ background: #fef3c7; border-radius: 8px; padding: .6rem .9rem; }}
  code {{ background: #f3f4f6; padding: .1rem .3rem; border-radius: 4px; word-break: break-all; }}
  li {{ margin: .3rem 0; }}
</style>
</head>
<body>
<main>
<h1>Pair your iPhone with this computer</h1>
<p>Open the Camera on the iPhone and point it at the code. Tap the Ahoy link that appears.</p>
<div class="code">{svg(code)}</div>
<p>This computer: <code>{address}</code></p>
<p class="warn"><strong>This code is a password.</strong> Anyone who scans it can send tasks to the
agent on this computer. Do not photograph or share it. Close this page when the phone is paired.</p>
<p>If the phone does not connect:</p>
<ul>
<li>The phone and this computer must be on the same Wi-Fi (or the same Tailscale network).</li>
<li>Windows Firewall must allow Ahoy. If Windows asked about "Python", choose <em>Allow</em> for
private networks. If it never asked, open PowerShell <em>as administrator</em> and run:<br>
<code>New-NetFirewallRule -DisplayName "Ahoy gateway" -Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow -Profile Private</code></li>
<li>If Windows treats this Wi-Fi as a <em>Public</em> network, the rule above does not apply. Set the
network to <em>Private</em> in Settings &rsaquo; Network &amp; internet &rsaquo; Wi-Fi &rsaquo; your network.</li>
<li>The Ahoy window must stay open: closing it stops Ahoy.</li>
</ul>
</main>
</body>
</html>
"""


def write(path: Path, link: pair.PairingLink) -> Path:
    """Write the page where only the current user can read it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(render(link), encoding="utf-8", newline="\n")
    try:
        from task_server.fsperm import restrict_to_user

        restrict_to_user(tmp)
    except Exception:
        pass
    os.replace(tmp, path)
    return path


def remove(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


def open_in_browser(path: Path) -> bool:
    """Open the local file with the default program for .html. False when that did not work."""
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
        import webbrowser

        return bool(webbrowser.open(path.as_uri()))
    except Exception:
        return False
