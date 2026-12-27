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

from ahoy_launcher import control as control_mod  # noqa: E402
from ahoy_launcher import sessions as sessions_mod  # noqa: E402
from ahoy_launcher import uiserver  # noqa: E402

VIEW = (470, 724)  # the window is 470 x 760 with its title bar

CLAUDE_OK = {"name": "claude", "title": "Claude Code", "state": "connected", "installed": True, "version": "2.1.0",
             "bad_path": False, "key": "CLAUDE_BIN", "install": "irm https://claude.ai/install.ps1 | iex",
             "login": "claude auth login", "unusable": "", "outdated": None}
CLAUDE_MISSING = dict(CLAUDE_OK, state="missing", installed=False, version="")
CLAUDE_OUT = dict(CLAUDE_OK, state="logged_out")
CODEX_MISSING = {"name": "codex", "title": "Codex", "state": "missing", "installed": False, "version": "",
                 "bad_path": False, "key": "CODEX_BIN", "install": "npm install -g @openai/codex",
                 "login": "codex login", "unusable": "", "outdated": None}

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
    "remote": "online",
    "checklist": {"folder": True, "agent": True, "agent_title": "Claude Code", "agent_signed_in": True, "paired": True},
    "autostart": {"supported": True, "enabled": False},
    "notify": {"supported": True, "enabled": True},
    "focus": None,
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
SCENES: dict[str, tuple] = {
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
    "18-remote-starting": (_with(remote="starting"), {"ui": {"tab": "settings"}}),
    "19-remote-off": (_with(remote="off"), {"ui": {"tab": "settings"}}),
    "15-about": (RUNNING, {"ui": {"about": True}}),
    "16-getting-started-reopened": (RUNNING, {"ui": {"checklist": True}}),
    "17-launcher-gone": (RUNNING, {"ui": {"lost": True}}),
    # sessions: the third value says which made-up sessions the stand-in answers with
    "20-sessions-list": (RUNNING, {}, "list"),
    "21-sessions-empty": (RUNNING, {}, "empty"),
    "22-tab-badge-on-settings": (RUNNING, {"ui": {"tab": "settings"}}, "badge"),
    "23-session-detail": (RUNNING, {"open": "s1"}, "detail"),
    "24-approval-short-command": (RUNNING, {"open": "s1"}, "short"),
    "25-approval-long-command": (RUNNING, {"open": "s1"}, "long"),
    "26-already-answered": (RUNNING, {"open": "s1", "ui": {"answer": "stale"}}, "stale"),
    "27-session-failed": (RUNNING, {"open": "s4"}, "list"),
    "28-sessions-while-stopped": (_with(phase="stopped", phone={"known": False, "connected": 0, "paired": True}),
                                  {"ui": {"tab": "sessions"}}, "list"),
    # Stop for one session: the question in the page, and the three ways it can end
    "29-stop-confirm": (RUNNING, {"open": "s1", "ui": {"stopping": True}}, "detail"),
    "30-stopping": (RUNNING, {"open": "s1", "ui": {"stopped": "done"}}, "detail"),
    "31-stop-nothing-to-stop": (RUNNING, {"open": "s3", "ui": {"stopped": "stale"}}, "list"),
    "32-stop-not-delivered": (RUNNING, {"open": "s1", "ui": {"stopped": "failed"}}, "detail"),
    "33-stop-while-waiting-for-approval": (RUNNING, {"open": "s1", "ui": {"stopping": True}}, "short"),
    "34-menu-notices-off": (_with(notify={"supported": True, "enabled": False},
                                  autostart={"supported": True, "enabled": True}), {"ui": {"menu": True}}),
}


# ── made-up sessions, in the shapes the task server sends ─────────────────
NOW = 1_800_000_000.0


def _iso(seconds_ago: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).isoformat(timespec="seconds")


def _session(sid, title, workdir, status, ago, *, waiting=0, unread=0, provider="Claude", model="Sonnet 4.5"):
    return {"id": sid, "title": title, "workdir": workdir, "status": status, "last_active_at": _iso(ago),
            "pending_permissions": waiting, "unread_reports": unread, "provider_name": provider, "model_label": model}


TEXTS = {
    "en": {
        "t1": "Fix the login test", "t2": "What is this project?", "t3": "Add the release notes for 0.4",
        "t4": "Run the nightly build", "t5": "Tidy the notes folder",
        "ask": "The login test fails on main. Find out why and fix it.",
        "a1": "I'll look at the failing test first.",
        "a2": "The test expects the old redirect. The handler now sends users to /home after sign-in, "
              "so the assertion is out of date. I'll update the test and run the suite.",
        "a3": "The test passes now. Before I finish I want to remove the stale snapshot folder.",
        "desc_short": "run the command rm -rf tests/__snapshots__/login",
        "desc_long": "run the command Get-ChildItem -Recurse -Filter *.snap | Where-Object { $_.LastWriteTime -lt "
                     "(Get-Date).AddDays(-30) } | Remove-Item -Force",
        "fail_ask": "Run the nightly build and tell me if it passes.",
        "fail_a": "Starting the build.",
        "fail_err": "The agent stopped with an error: the connection to the model was lost (network timeout). "
                    "Nothing was changed after the last step shown above.",
    },
    "zh": {
        "t1": "修好登录测试", "t2": "这个项目是做什么的？", "t3": "补上 0.4 版的更新说明",
        "t4": "跑一遍夜间构建", "t5": "整理一下笔记文件夹",
        "ask": "main 分支上登录测试挂了，查一下原因并修好。",
        "a1": "我先看看是哪条测试失败了。",
        "a2": "测试还在等旧的跳转地址。现在登录成功后会跳到 /home，所以断言过时了。我来改测试，再把整套测试跑一遍。",
        "a3": "测试已经通过了。收尾之前，我想把过期的快照文件夹删掉。",
        "desc_short": "执行命令 rm -rf tests/__snapshots__/login",
        "desc_long": "执行命令 Get-ChildItem -Recurse -Filter *.snap | Where-Object { $_.LastWriteTime -lt "
                     "(Get-Date).AddDays(-30) } | Remove-Item -Force",
        "fail_ask": "跑一遍夜间构建，告诉我过没过。",
        "fail_a": "开始构建。",
        "fail_err": "Agent 出错停下了：和模型的连接断了（网络超时）。上面最后一步之后没有再改动任何东西。",
    },
}

LONG_COMMAND = "\n".join([
    "$ErrorActionPreference = 'Stop'",
    "$old = (Get-Date).AddDays(-30)",
    "Get-ChildItem -Path .\\tests -Recurse -Filter *.snap |",
    "  Where-Object { $_.LastWriteTime -lt $old } |",
    "  ForEach-Object {",
    "    Write-Host \"removing $($_.FullName)\"",
    "    Remove-Item -LiteralPath $_.FullName -Force",
    "  }",
    "Get-ChildItem -Path .\\tests\\__snapshots__ -Directory |",
    "  Where-Object { -not (Get-ChildItem $_.FullName) } |",
    "  Remove-Item -Force",
    "git add -A tests",
    "git commit -m \"test: drop snapshots older than 30 days\"",
    "npm run test -- --ci --reporter=dot --testPathPattern=login --updateSnapshot=false --maxWorkers=2 --silent",
    "Write-Host 'done'",
])


def _events(lang: str, upto: int = 99) -> list[dict]:
    words = TEXTS[lang]
    rows = [
        ("user_instruction", {"text": words["ask"]}),
        ("assistant_text", {"text": words["a1"]}),
        ("tool_use", {"name": "Bash", "tool_use_id": "u1", "input": {"command": "npm run test -- login"}}),
        ("tool_result", {"tool_use_id": "u1", "is_error": True,
                         "content": "FAIL tests/login.test.ts\n  expected redirect to /dashboard\n  received /home\n"
                                    "Tests: 1 failed, 41 passed"}),
        ("tool_use", {"name": "Read", "tool_use_id": "u2", "input": {"file_path": "D:\\code\\acme-web\\src\\auth\\login.ts"}}),
        ("tool_result", {"tool_use_id": "u2", "content": "export async function login(request) {\n  ...\n}"}),
        ("assistant_text", {"text": words["a2"]}),
        ("tool_use", {"name": "Edit", "tool_use_id": "u3", "input": {"file_path": "tests/login.test.ts"}}),
        ("file_diff", {"tool_use_id": "u3", "path": "tests/login.test.ts", "added": 3, "removed": 3}),
        ("tool_result", {"tool_use_id": "u3", "content": "updated"}),
        ("tool_use", {"name": "Bash", "tool_use_id": "u4", "input": {"command": "npm run test"}}),
        ("tool_result", {"tool_use_id": "u4", "content": "Tests: 42 passed"}),
        ("assistant_text", {"text": words["a3"]}),
    ]
    return [{"seq": index + 1, "ts": "", "kind": kind, "payload": payload, "task_id": "t1"}
            for index, (kind, payload) in enumerate(rows[:upto])]


def _request(lang: str, long: bool) -> dict:
    words = TEXTS[lang]
    return {"request_id": "req0000000a1" if not long else "req0000000b2", "task_id": "t1", "session_id": "s1",
            "kind": "confirm", "tool": "PowerShell" if long else "Bash",
            "description": words["desc_long"] if long else words["desc_short"],
            "input": {"command": LONG_COMMAND if long else "rm -rf tests/__snapshots__/login"},
            "question": "", "options": [], "dropped": 0, "plan_text": None}


def session_data(lang: str, kind: str) -> dict:
    """``{"sessions": [...], "tasks": [...], "events": {...}, "requests": [...]}`` for one kind of scene."""
    words = TEXTS[lang]
    waiting = kind in ("list", "badge", "short", "long")
    rows = [
        _session("s1", words["t1"], "D:\\code\\acme-web", "waiting" if waiting else "running", 120 if waiting else 5,
                 waiting=1 if waiting else 0),
        _session("s2", words["t2"], "D:\\Unity\\Arrow_Puzzle", "running", 20, provider="Codex", model="GPT-5 Codex"),
        _session("s3", words["t3"], "D:\\code\\acme-web", "idle", 3 * 3600, unread=1),
        _session("s4", words["t4"], "D:\\code\\acme-web", "idle", 5 * 3600),
        _session("s5", words["t5"], "D:\\code\\notes", "idle", 26 * 3600),
    ]
    failed = [
        {"seq": 1, "kind": "user_instruction", "payload": {"text": words["fail_ask"]}},
        {"seq": 2, "kind": "assistant_text", "payload": {"text": words["fail_a"]}},
        {"seq": 3, "kind": "tool_use", "payload": {"name": "Bash", "tool_use_id": "f1", "input": {"command": "npm run build:nightly"}}},
        {"seq": 4, "kind": "tool_result", "payload": {"tool_use_id": "f1", "content": "compiled 212 modules"}},
        {"seq": 5, "kind": "error", "payload": {"message": words["fail_err"]}},
    ]
    requests = []
    if kind in ("short", "list", "badge"):
        requests = [_request(lang, False)]
    elif kind == "long":
        requests = [_request(lang, True)]
    return {
        "sessions": [] if kind == "empty" else rows,
        "tasks": [{"session_id": "s4", "status": "failed"}, {"session_id": "s1", "status": "running"}],
        "events": {"s1": _events(lang, 12 if kind == "detail" else 99), "s4": failed},
        "requests": requests,
    }


class StandIn:
    """Answers like :class:`ahoy_launcher.control.Controller`, with the data of one scene."""

    def __init__(self, status: dict, data: dict | None = None) -> None:
        self._status = status
        self._data = data or {"sessions": [], "tasks": [], "events": {}, "requests": []}

    # Sessions go through the real mapping (ahoy_launcher.sessions), fed with made-up answers of
    # the task server.
    def session_list(self) -> dict:
        if self._status["phase"] != "running":
            return {"ok": False, "reason": "stopped"}
        last = sessions_mod.last_task_statuses(self._data["tasks"])
        rows = sessions_mod.sort_rows([sessions_mod.session_row(view, last.get(view["id"]), NOW)
                                       for view in self._data["sessions"]])
        return {"ok": True, "sessions": rows, "waiting": sum(1 for row in rows if row["state"] == "waiting")}

    def session_detail(self, session_id: str, after: int) -> dict:
        view = next((item for item in self._data["sessions"] if item["id"] == session_id), None)
        if view is None:
            return {"ok": False, "reason": "unknown"}
        last = sessions_mod.last_task_statuses(self._data["tasks"])
        events = [event for event in self._data["events"].get(session_id, []) if event["seq"] > after]
        lines, top = sessions_mod.lines_for(events)
        requests = [sessions_mod.request_view(item) for item in self._data["requests"] if item["session_id"] == session_id]
        return {"ok": True, "session": sessions_mod.session_row(view, last.get(session_id), NOW), "lines": lines,
                "next": max(after, top), "earlier": False, "requests": requests}

    def session_decide(self, session_id: str, request_id: str, decision: str) -> dict:
        return {"result": "stale"}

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
    status, open_, *kind = SCENES[scene]
    # The failure card shows the log the way the controller hands it over for this language.
    status = copy.deepcopy(status)
    for failure in status.get("failures") or []:
        for log in failure.get("logs") or []:
            log["lines"] = control_mod.log_excerpt(log["lines"], lang)
    icon = REPO / "windows" / "installer" / "ahoy.ico"
    preview = dict(open_, theme=theme)
    if not kind:  # the scenes from before the tabs show what is on the Settings tab
        preview["ui"] = {"tab": "settings", **preview.get("ui", {})}
    server = uiserver.UiServer(StandIn(status, session_data(lang, kind[0] if kind else "empty")), lang=lang, preview=preview,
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
