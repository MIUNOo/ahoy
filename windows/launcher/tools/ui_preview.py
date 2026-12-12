# SPDX-License-Identifier: AGPL-3.0-only
"""Screenshots of the Ahoy window on a Mac, without Windows and without a browser to install.

    swiftc -O -o /tmp/snap windows/launcher/tools/snap.swift
    python windows/launcher/tools/ui_preview.py --snap /tmp/snap --out /tmp/win-ui

For every scene below it starts the real page server (:mod:`ahoy_launcher.uiserver`) with a stand-in
for the controller that answers with made-up data, and renders the page with the system WebKit, in
English and Chinese, light and dark. The page is the real one; the fonts are the Mac's (Windows
uses Segoe UI and Microsoft YaHei UI), so widths differ a little from the real window.

All data here is invented: ``acme-web``, ``alice``, ``192.168.1.20``.

``--serve <scene>`` keeps one scene open in the default browser instead (for working on the page).
"""

from __future__ import annotations

import argparse
import copy
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
for extra in (HERE.parent / "src", REPO / "task_server" / "src", REPO / "voice_gateway" / "src"):
    sys.path.insert(0, str(extra))

from ahoy_launcher import uiserver  # noqa: E402

VIEW = (470, 724)  # the window is 470 x 760 with its title bar

CLAUDE_OK = {"name": "claude", "title": "Claude Code", "state": "connected", "installed": True, "version": "2.1.0",
             "bad_path": False, "key": "CLAUDE_BIN", "install": "irm https://claude.ai/install.ps1 | iex",
             "login": "claude auth login", "bundled": False, "unusable": "", "outdated": None}
CLAUDE_MISSING = dict(CLAUDE_OK, state="missing", installed=False, version="")
CLAUDE_OUT = dict(CLAUDE_OK, state="logged_out")
CODEX_MISSING = {"name": "codex", "title": "Codex", "state": "missing", "installed": False, "version": "",
                 "bad_path": False, "key": "CODEX_BIN", "install": "npm install -g @openai/codex",
                 "login": "codex login", "bundled": False, "unusable": "", "outdated": None}

FOLDERS = [
    {"path": "D:\\code\\acme-web", "ok": True, "code": ""},
    {"path": "D:\\code\\notes", "ok": True, "code": ""},
]

RUNNING = {
    "phase": "running",
    "reason": "",
    "failures": [],
    "ports": {"task": 8091, "gateway": 8092},
    "folders": FOLDERS,
    "picking": False,
    "notice": None,
    "agents": [CLAUDE_OK, CODEX_MISSING],
    "agents_checking": False,
    "phone": {"known": True, "connected": 1, "paired": True},
    "checklist": {"folder": True, "agent": True, "agent_title": "Claude Code", "agent_signed_in": True, "paired": True},
    "autostart": {"supported": True, "enabled": False},
    "network_public": False,
    "build": {"version": "0.1.0", "build": "412", "commit": "abc1234"},
}


def _with(**changes) -> dict:
    state = copy.deepcopy(RUNNING)
    state.update(changes)
    return state


FIRST_RUN = _with(
    folders=[], agents=[CLAUDE_MISSING, CODEX_MISSING],
    phone={"known": True, "connected": 0, "paired": False},
    checklist={"folder": False, "agent": False, "agent_title": "", "agent_signed_in": False, "paired": False},
)
HALF_WAY = _with(
    agents=[CLAUDE_OUT, CODEX_MISSING], folders=FOLDERS[:1],
    phone={"known": True, "connected": 0, "paired": False},
    checklist={"folder": True, "agent": False, "agent_title": "", "agent_signed_in": False, "paired": False},
)
GATEWAY_LOG = [
    "10:42:07 [info     ] 配置已加载                     ws_port=8092",
    "10:42:08 [info     ] VAD 模型已就绪",
    "10:42:08 [error    ] 网关启动失败",
    "Traceback (most recent call last):",
    '  File "voice_gateway\\ws_server.py", line 3492, in main',
    "    asyncio.run(serve(settings))",
    "OSError: [WinError 10048] Only one usage of each socket address (protocol/network address/port)",
    "is normally permitted: ('0.0.0.0', 8092)",
]

# name -> (status, what is open in the page)
SCENES: dict[str, tuple[dict, dict]] = {
    "01-first-run": (FIRST_RUN, {}),
    "02-running": (RUNNING, {}),
    "03-failed-service-log": (_with(
        phase="failed",
        failures=[{"kind": "exited", "service": "ws-gateway", "port": 8092, "code": 1, "port_hint": True,
                   "logs": [{"file": "ws-gateway.log", "lines": GATEWAY_LOG}]}],
        phone={"known": False, "connected": 0, "paired": True}), {}),
    "04-failed-port-busy": (_with(
        phase="failed",
        failures=[{"kind": "port", "service": "task-server", "port": 8091, "port_hint": False, "logs": []}],
        phone={"known": False, "connected": 0, "paired": True}), {}),
    "05-folder-refused": (_with(notice={"kind": "refused", "path": "C:\\Users\\alice", "code": "path_is_home_or_above"}), {}),
    "06-wide-folder-confirm": (_with(notice={"kind": "broad", "path": "C:\\Users\\alice\\Documents"}), {}),
    "07-remove-confirm": (RUNNING, {"ui": {"removing": "D:\\code\\notes"}}),
    "08-pairing-code": (_with(phone={"known": True, "connected": 0, "paired": False},
                              checklist=dict(RUNNING["checklist"], paired=False)), {"pairing": True}),
    "09-menu-open": (RUNNING, {"ui": {"menu": True}}),
    "10-stopped": (_with(phase="stopped", phone={"known": False, "connected": 0, "paired": True}), {}),
    "11-starting": (_with(phase="starting", agents=None, agents_checking=True,
                          phone={"known": False, "connected": 0, "paired": True}), {}),
    "12-restarting-after-folder-change": (_with(phase="restarting", reason="folders",
                                                phone={"known": False, "connected": 0, "paired": True}), {}),
    "13-choosing-folder": (dict(FIRST_RUN, picking=True), {}),
    "14-signed-out-agent": (HALF_WAY, {}),
    "15-about": (RUNNING, {"ui": {"about": True}}),
    "16-getting-started-reopened": (RUNNING, {"ui": {"checklist": True}}),
    "17-launcher-gone": (RUNNING, {"ui": {"lost": True}}),
}


class StandIn:
    """Answers like :class:`ahoy_launcher.control.Controller`, with the data of one scene."""

    def __init__(self, status: dict) -> None:
        self._status = status

    def status(self) -> dict:
        return copy.deepcopy(self._status)

    def pairing(self) -> dict:
        from voice_gateway import pair, qr

        link = pair.PairingLink("192.168.1.20", 8092, "made-up-secret-for-the-screenshot-0000000000")
        code = qr.encode(link.url, level="M")
        return {"ok": True, "host": link.host, "port": link.port, "size": code.size,
                "rows": ["".join("1" if cell else "0" for cell in row) for row in code.modules],
                "network_public": False}

    def request(self, command: str, reason: str = "") -> bool:
        return True

    def log(self, text: str = "") -> None:
        pass

    def __getattr__(self, name: str):
        return lambda *args, **kwargs: {"result": "ok"}


def server_for(scene: str, lang: str, theme: str) -> uiserver.UiServer:
    status, open_ = SCENES[scene]
    icon = REPO / "windows" / "installer" / "ahoy.ico"
    preview = dict(open_, theme=theme)
    server = uiserver.UiServer(StandIn(status), lang=lang, preview=preview,
                               icon=icon.read_bytes() if icon.is_file() else None)
    server.start()
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--snap", help="the compiled snap.swift")
    parser.add_argument("--out", help="folder for the PNG files")
    parser.add_argument("--only", action="append", help="render only scenes whose name contains this")
    parser.add_argument("--scale", default="2")
    parser.add_argument("--serve", help="open one scene in the default browser and keep serving it")
    parser.add_argument("--lang", default="en")
    parser.add_argument("--theme", default="light")
    args = parser.parse_args()

    if args.serve:
        import webbrowser

        server = server_for(args.serve, args.lang, args.theme)
        webbrowser.open(server.window_url())
        print(f"serving {args.serve} on {server.origin} (Ctrl+C to stop)")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            server.stop()
        return 0

    if not (args.snap and args.out):
        parser.error("--snap and --out are needed (or --serve)")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    count = 0
    for scene in SCENES:
        if args.only and not any(part in scene for part in args.only):
            continue
        for lang in ("en", "zh"):
            for theme in ("light", "dark"):
                server = server_for(scene, lang, theme)
                target = out / f"{scene}.{lang}.{theme}.png"
                try:
                    done = subprocess.run(
                        [args.snap, server.window_url(), str(target), str(VIEW[0]), str(VIEW[1]), args.scale],
                        capture_output=True, text=True, timeout=60, check=False,
                    )
                finally:
                    server.stop()
                if done.returncode != 0:
                    print(f"FAILED {target.name}: {done.stderr.strip()}")
                    return 1
                count += 1
    print(f"{count} screenshots in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
