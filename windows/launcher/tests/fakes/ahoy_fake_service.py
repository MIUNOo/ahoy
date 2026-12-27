# SPDX-License-Identifier: AGPL-3.0-only
"""Stand-ins for the services, for the launcher's tests.

    python -m ahoy_fake_service task | gateway | bridge

They behave like the real ones as far as the launcher can tell: they find ``.env`` through
``SPEECH2AGENT_ROOT``, write to ``AHOY_LOG_FILE``, listen on the configured port, and stop on
Ctrl+Break (Windows) or SIGINT. ``FAKE_<ROLE>_MODE`` in ``.env`` changes the behaviour:
``die`` (exit at once with a port error in the log), ``stubborn`` (ignore the request to stop),
``child`` (start a child process of its own and record its pid).

``bridge`` stands in for the remote service: it writes the status file (``FAKE_BRIDGE_MODE=refuse``:
exit the way the real one does without a usable configuration).

The task stand-in also answers the session endpoints the window uses: see ``fake_tasks.py``.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path


def settings() -> dict[str, str]:
    out = {}
    for line in (Path(os.environ["SPEECH2AGENT_ROOT"]) / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
    return out


def log(text: str) -> None:
    with open(os.environ["AHOY_LOG_FILE"], "a", encoding="utf-8") as handle:
        handle.write(text + "\n")


def main() -> int:
    role = sys.argv[1]
    env = settings()
    mode = env.get(f"FAKE_{role.upper()}_MODE", "")
    log(f"fake {role} starting, mode={mode or 'normal'}, token={env.get('WS_AUTH_TOKEN', '')}")
    if mode == "die":
        log("OSError: [WinError 10048] Only one usage of each socket address is normally permitted")
        print("fake early failure on stderr", file=sys.stderr, flush=True)
        return 1

    stop = threading.Event()

    def on_signal(signum, frame):
        if mode != "stubborn":
            stop.set()

    signal.signal(signal.SIGINT, on_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_signal)

    root = Path(os.environ["SPEECH2AGENT_ROOT"])
    if mode == "child":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        (root / f"{role}.child.pid").write_text(str(child.pid), encoding="utf-8")

    if role == "bridge":
        folder = root / "data" / "iroh"
        folder.mkdir(parents=True, exist_ok=True)
        if mode == "refuse":
            return 78
        (folder / "iroh-status.json").write_text(json.dumps({
            "endpoint_id": "ab" * 32, "relay_url": env.get("IROH_RELAY_URL", ""), "online": True, "pid": os.getpid(),
        }), encoding="utf-8")
    elif role == "task":
        folders = [part for part in env.get("ALLOWED_DIRS", "").split(";") if part.strip()]

        # Sessions and Allow / Deny answer from sessions.json in the settings folder (see fake_tasks).
        from fake_tasks import FakeTasks

        tasks = FakeTasks(root, health={"ok": True, "allowed_dirs": len(folders)})
        tasks.ensure_token()
        Handler = tasks.handler()  # noqa: N806

        server = ThreadingHTTPServer(("127.0.0.1", int(env["TASK_SERVER_PORT"])), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    else:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", int(env["WS_PORT"])))
        listener.listen(8)

        def accept() -> None:
            while True:
                try:
                    connection, _ = listener.accept()
                    connection.close()
                except OSError:
                    return

        threading.Thread(target=accept, daemon=True).start()

    (root / f"{role}.pid").write_text(str(os.getpid()), encoding="utf-8")
    while not stop.is_set():
        time.sleep(0.05)
    log(f"fake {role} stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
