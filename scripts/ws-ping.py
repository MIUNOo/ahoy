# SPDX-License-Identifier: AGPL-3.0-only
"""Check that the WebSocket gateway is up and enforces its token.

    python scripts/ws-ping.py ws://127.0.0.1:8092          # token from the WS_AUTH_TOKEN environment variable

1. Connects with a wrong token and expects to be refused (``error`` frame, code ``unauthorized``).
2. Connects with the right token and expects the gateway's first frames (anything but ``error``).

Prints only frame types, never the token. Exit code 0 = healthy. Used by the Windows smoke test
(``scripts/windows-smoke.ps1``); works on every platform.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import websockets

TIMEOUT = 10.0


async def _first_frames(url: str, token: str, limit: int = 3) -> list[dict]:
    frames: list[dict] = []
    async with websockets.connect(url, open_timeout=TIMEOUT) as ws:
        await ws.send(json.dumps({"type": "hello", "token": token, "platform": "smoke"}))
        try:
            while len(frames) < limit:
                raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
                if isinstance(raw, str):
                    frames.append(json.loads(raw))
                    if frames[-1].get("type") == "error":
                        break
        except (TimeoutError, asyncio.TimeoutError, websockets.ConnectionClosed):
            pass
    return frames


async def main(url: str) -> int:
    token = os.environ.get("WS_AUTH_TOKEN", "")
    if not token:
        print("WS_AUTH_TOKEN is not set in the environment")
        return 2
    refused = await _first_frames(url, "wrong-" + "x" * 16)
    kinds = [(f.get("type"), f.get("code")) for f in refused]
    if not any(kind == "error" and code == "unauthorized" for kind, code in kinds):
        print(f"gateway did not refuse a wrong token: {kinds}")
        return 1
    print("wrong token: refused (unauthorized)")
    accepted = await _first_frames(url, token)
    kinds = [f.get("type") for f in accepted]
    if not kinds or "error" in kinds:
        print(f"gateway did not accept the right token: {kinds}")
        return 1
    print(f"right token: accepted, first frames: {kinds}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(main(sys.argv[1])))
