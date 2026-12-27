# SPDX-License-Identifier: AGPL-3.0-only
"""Check the Ahoy window's page server on an installed copy (used by the installer smoke test).

    python windows/check-ui.py check <settings folder> <record file>
    python windows/check-ui.py quit  <settings folder> <record file>

The smoke test starts the window launcher with a stand-in for the browser
(``AHOY_UI_BROWSER_CMD`` -> ``windows/launcher/tests/fakes/record_browser.py``), which writes the
address the launcher opens into ``<record file>``. That address carries a one-time ticket, the only
way in. This script takes the newest address and:

``check``  the server answers only with the secret (no ticket, a wrong ticket, a used ticket, no
           key: 403), refuses a wrong Host and a foreign or missing Origin even with the key, sends
           no CORS headers, reports both services running and the saved folder, draws the right
           pairing code without the secret as text, answers for the sessions only with the key (and
           lists a session made on the real task server), and "start at sign-in" is off, can be switched
           on (the per-user Run value appears, pointing at the installed pythonw.exe) and off
           again. It leaves it ON, for the uninstall check that follows.
``quit``   asks the launcher to quit through the page (the smoke test then looks for leftovers).

Prints what it checked, never the ticket, the key or the connection secret. Run it with the
bundled Python. Exit code 0 = passed.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

from dotenv import dotenv_values

from ahoy_launcher import autostart, remote
from ahoy_launcher.paths import Paths
from voice_gateway import pair, qr

KEY_HEADER = "X-Ahoy-Key"


class Failed(Exception):
    pass


def expect(condition: bool, what: str) -> None:
    if not condition:
        raise Failed(what)
    print(f"ok: {what}")


def call(port: int, method: str, path: str, *, key: str | None = None, host: str | None = None,
         origin: str | None = "same", body: dict | None = None) -> tuple[int, dict[str, str], str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    connection.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
    if key:
        connection.putheader(KEY_HEADER, key)
    if origin is not None:
        connection.putheader("Origin", f"http://127.0.0.1:{port}" if origin == "same" else origin)
    data = b""
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        connection.putheader("Content-Type", "application/json")
    if method == "POST":
        connection.putheader("Content-Length", str(len(data)))
    connection.endheaders(data if data else None)
    response = connection.getresponse()
    text = response.read().decode("utf-8", "replace")
    headers = {name.lower(): value for name, value in response.getheaders()}
    connection.close()
    return response.status, headers, text


def newest_address(record: Path, seconds: float = 60.0) -> tuple[int, str]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            lines = [line.strip() for line in record.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            lines = []
        if lines:
            found = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/\?t=([A-Za-z0-9_\-]{40,})", lines[-1])
            if not found:
                raise Failed("the launcher opened an address of an unexpected form")
            return int(found.group(1)), found.group(2)
        time.sleep(0.5)
    raise Failed(f"the launcher did not open its window within {int(seconds)} seconds")


def open_page(port: int, ticket: str) -> tuple[str, dict[str, str], str]:
    status, headers, text = call(port, "GET", f"/?t={ticket}", origin=None)
    if status != 200:
        raise Failed(f"the page was not served for a fresh ticket (HTTP {status})")
    boot = re.search(r'<script type="application/json" id="boot">(.*?)</script>', text, re.S)
    if not boot:
        raise Failed("the page has no start data")
    return json.loads(boot.group(1))["key"], headers, text


def run_value() -> str | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart.RUN_KEY) as key:
            return str(winreg.QueryValueEx(key, autostart.VALUE_NAME)[0])
    except OSError:
        return None


def check(root: Path, record: Path) -> None:
    values = dotenv_values(root / ".env", encoding="utf-8")
    token = (values.get("WS_AUTH_TOKEN") or "").strip()
    if len(token) < 32:
        raise Failed("no connection secret in the settings")
    port, ticket = newest_address(record)
    state = json.loads((root / "run" / "state.json").read_text(encoding="utf-8"))
    expect(state.get("ui") is True and state.get("ui_port") == port, f"the launcher has a window and serves it on 127.0.0.1:{port}")
    expect(ticket not in json.dumps(state), "the ticket is not in the state file")

    # ── only with the secret ──────────────────────────
    expect(call(port, "GET", "/", origin=None)[0] == 403, "the page without a ticket: 403")
    expect(call(port, "GET", "/?t=" + "x" * 43, origin=None)[0] == 403, "the page with a wrong ticket: 403")
    expect(call(port, "GET", "/api/status")[0] == 403, "the status without the key: 403")
    expect(call(port, "GET", "/api/status", key="x" * 43)[0] == 403, "the status with a wrong key: 403")
    expect(call(port, "GET", f"/?t={ticket}", origin=None, host=f"localhost:{port}")[0] == 403,
           "the page with the right ticket but Host: localhost: 403")
    expect(call(port, "GET", f"/?t={ticket}", origin=None, host="evil.example")[0] == 403,
           "the page with the right ticket but a foreign Host: 403")
    key, headers, text = open_page(port, ticket)
    text_of_page = text
    expect(call(port, "GET", f"/?t={ticket}", origin=None)[0] == 403, "the same ticket a second time: 403")
    policy = headers.get("content-security-policy", "")
    expect("default-src 'none'" in policy and "unsafe-inline" not in policy, "the page's content policy forbids everything but itself")
    expect(token not in text and key != token, "the connection secret is not in the page")
    foreign = set(re.findall(r"https?://[^\s\"'<>)]+", text)) - {"http://www.w3.org/2000/svg"}
    expect(not foreign, "the page names no address on the network")

    # ── Host and Origin, with the key ─────────────────
    status, headers, text = call(port, "GET", "/api/status", key=key)
    expect(status == 200, "the status with the key: 200")
    expect(not [name for name in headers if name.startswith("access-control-")], "no CORS headers")
    for host in (f"localhost:{port}", "evil.example", f"evil.example:{port}", "127.0.0.1"):
        if call(port, "GET", "/api/status", key=key, host=host)[0] != 403:
            raise Failed(f"Host {host!r} was accepted")
    print("ok: a wrong Host is refused even with the key (DNS rebinding)")
    for origin in ("https://evil.example", "null", f"http://localhost:{port}", None):
        if call(port, "POST", "/api/stop", key=key, origin=origin, body={})[0] != 403:
            raise Failed(f"a POST with Origin {origin!r} was accepted")
    print("ok: a POST with a foreign or missing Origin is refused even with the key")
    expect(call(port, "POST", "/api/folders/pick", key=key, body={"path": "C:\\"})[0] == 400,
           "the page cannot submit a folder to add (400)")

    # ── what the window shows ─────────────────────────
    deadline = time.monotonic() + 240
    answer: dict = {}
    while time.monotonic() < deadline:
        answer = json.loads(call(port, "GET", "/api/status", key=key)[2])
        if answer.get("phase") in ("running", "failed"):
            break
        time.sleep(1)
    expect(answer.get("phase") == "running" and answer.get("failures") == [],
           "the status says both services are running (the refused POSTs above stopped nothing)")
    services = json.loads((root / "run" / "state.json").read_text(encoding="utf-8")).get("services") or {}
    expect({"task-server", "ws-gateway"} <= set(services) <= {"task-server", "ws-gateway", "iroh-bridge"},
           f"the state file names the service processes ({len(services)})")
    expect(answer.get("remote") in ("online", "starting", "off"), f"the status row of the remote service: {answer.get('remote')}")
    saved = [part for part in (values.get("ALLOWED_DIRS") or "").split(";") if part.strip()]
    expect(bool(saved) and [folder["path"] for folder in answer["folders"]] == saved and all(f["ok"] for f in answer["folders"]),
           f"the window lists the saved folder ({len(saved)})")
    expect(token not in json.dumps(answer), "the connection secret is not in the status")
    agents_seen = None
    for _ in range(60):
        agents_seen = json.loads(call(port, "GET", "/api/status", key=key)[2]).get("agents")
        if agents_seen is not None:
            break
        time.sleep(1)
    expect(agents_seen is not None and [agent["name"] for agent in agents_seen] == ["claude", "codex"],
           "Claude Code and Codex are reported: " + ", ".join(f"{a['name']}={a['state']}" for a in agents_seen or []))
    # Ahoy does not include Claude Code. No Claude Code is installed on the test machine, so the
    # window must say "not installed" and show the command that installs it, while both services
    # run (checked above). A machine that has its own Claude Code reports that one instead.
    claude = next((agent for agent in agents_seen or [] if agent["name"] == "claude"), {})
    expect("bundled" not in claude, "the window is told nothing about a Claude Code inside Ahoy")
    own = shutil.which("claude")
    if own is None:
        expect(claude.get("installed") is False and claude.get("state") == "missing" and not claude.get("version"),
               "with no Claude Code on this computer, Claude Code is reported as not installed")
        expect(claude.get("install") == "irm https://claude.ai/install.ps1 | iex",
               f"the window shows the command that installs Claude Code: {claude.get('install')}")
    else:
        print(f"note: this machine has its own Claude Code ({own}); it is reported as {claude.get('state')}")

    status, headers, text = call(port, "POST", "/api/pairing", key=key, body={})
    code = json.loads(text)
    expect(status == 200 and code.get("ok") is True, f"a pairing code for {code.get('host')}:{code.get('port')}")
    expect(token not in text and "speech2agent" not in text, "the pairing answer has no link and no secret as text")
    found = remote.peer(Paths(root)) if code.get("remote") else None
    expected = qr.encode(pair.PairingLink(code["host"], code["port"], token, found.endpoint_id if found else None,
                                          found.relay_url if found else None).url, level="M")
    expect(code["rows"] == ["".join("1" if cell else "0" for cell in row) for row in expected.modules],
           f"the squares are the code of the pairing link ({expected.size}x{expected.size})")
    expect(not (root / "run" / "pairing.html").exists(), "the pairing code was not written to disk")

    # ── sessions ──────────────────────────────────────
    console_token = ""
    try:
        console_token = (root / "data" / "console_token").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    expect(len(console_token) >= 32, "the task server wrote its console token (the launcher needs it for Allow / Deny)")
    expect(console_token not in text_of_page and console_token not in json.dumps(answer),
           "the console token is not in the page or the status")
    expect(call(port, "GET", "/api/sessions")[0] == 403, "the sessions without the key: 403")
    expect(call(port, "GET", "/api/sessions", key="x" * 43)[0] == 403, "the sessions with a wrong key: 403")
    expect(call(port, "GET", "/api/sessions", key=key, host=f"localhost:{port}")[0] == 403,
           "the sessions with the key but Host: localhost: 403")
    expect(call(port, "GET", "/api/session?id=abc&after=0")[0] == 403, "a conversation without the key: 403")
    status, _, text = call(port, "GET", "/api/sessions", key=key)
    listed = json.loads(text)
    expect(status == 200 and listed.get("ok") is True and isinstance(listed.get("sessions"), list),
           f"the sessions with the key: answered by the real task server ({len(listed.get('sessions') or [])} so far)")
    expect(call(port, "GET", "/api/session?id=..%2Fhealth&after=0", key=key)[0] == 400,
           "a conversation is asked for by a plain id only (400)")
    for origin in ("https://evil.example", None):
        if call(port, "POST", "/api/sessions/decide", key=key, origin=origin,
                body={"session": "abc", "request": "abc", "decision": "allow"})[0] != 403:
            raise Failed(f"Allow with Origin {origin!r} was accepted")
    print("ok: Allow with a foreign or missing Origin is refused even with the key")
    status, _, text = call(port, "POST", "/api/sessions/decide", key=key,
                           body={"session": "abc", "request": "abc", "decision": "allow"})
    expect(status == 200 and json.loads(text) == {"result": "refused"},
           "Allow for a request the window never showed approves nothing")
    # A session can be made without an agent: the phone would do this through the gateway.
    task_port = int(answer["ports"]["task"])
    made = ""
    try:
        connection = http.client.HTTPConnection("127.0.0.1", task_port, timeout=60)
        connection.request("POST", "/sessions", body=json.dumps({"workdir": saved[0], "title": "smoke test"}),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        reply = response.read().decode("utf-8", "replace")
        connection.close()
        if response.status == 200:
            made = str(json.loads(reply).get("id") or "")
        else:
            print(f"note: the task server did not make a session (HTTP {response.status}); the list is checked empty only")
    except (OSError, ValueError) as exc:
        print(f"note: could not ask the task server for a session ({exc.__class__.__name__})")
    if made:
        row: dict = {}
        for _ in range(30):
            rows = json.loads(call(port, "GET", "/api/sessions", key=key)[2]).get("sessions") or []
            row = next((item for item in rows if item.get("id") == made), {})
            if row:
                break
            time.sleep(0.5)
        expect(row.get("title") == "smoke test" and row.get("state") == "idle",
               f"a session made on the task server appears in the window's list (state {row.get('state')}, "
               f"agent {row.get('agent')!r})")
        expect(os.path.normcase(os.path.realpath(row.get("folder") or "")) == os.path.normcase(os.path.realpath(saved[0])),
               "the session is in the saved folder")
        status, _, text = call(port, "GET", f"/api/session?id={made}&after=0", key=key)
        opened = json.loads(text)
        expect(status == 200 and opened.get("ok") is True and opened.get("lines") == [] and opened.get("requests") == [],
               "the conversation of that session opens (empty, nothing waiting)")
        expect(console_token not in text, "the console token is not in the conversation answer")
        status, _, text = call(port, "POST", "/api/sessions/decide", key=key,
                               body={"session": made, "request": "abc", "decision": "allow"})
        expect(status == 200 and json.loads(text) == {"result": "refused"},
               "Allow in that session for a request that does not exist approves nothing")

    # ── start at sign-in ──────────────────────────────
    expect(answer["autostart"] == {"supported": True, "enabled": False} and run_value() is None,
           "start at sign-in is off by default (no Run value)")
    result = json.loads(call(port, "POST", "/api/autostart", key=key, body={"enabled": True})[2])
    value = run_value() or ""
    expect(result.get("enabled") is True and value.endswith("-I -m ahoy_launcher gui --background"),
           "switched on: the per-user Run value starts the launcher in the background")
    program = value.split('"')[1] if value.startswith('"') else value.split(" ")[0]
    expect(os.path.basename(program).lower() == "pythonw.exe" and os.path.isfile(program)
           and os.path.normcase(program).startswith(os.path.normcase(sys.prefix)),
           "the Run value points at the installed pythonw.exe")
    result = json.loads(call(port, "POST", "/api/autostart", key=key, body={"enabled": False})[2])
    expect(result.get("enabled") is False and run_value() is None, "switched off: the Run value is gone")
    call(port, "POST", "/api/autostart", key=key, body={"enabled": True})
    expect(run_value() is not None, "switched on again and left on (the uninstaller must remove it)")


def quit_(root: Path, record: Path) -> None:
    port, ticket = newest_address(record)
    key, _, _ = open_page(port, ticket)
    status, _, _ = call(port, "POST", "/api/quit", key=key, body={})
    expect(status == 200, "Quit Ahoy was accepted")


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] not in ("check", "quit"):
        print(__doc__)
        return 2
    try:
        (check if argv[0] == "check" else quit_)(Path(argv[1]), Path(argv[2]))
    except Failed as exc:
        print(f"FAIL: {exc}")
        return 1
    except Exception as exc:  # never a traceback with an address in it
        print(f"FAIL: {exc.__class__.__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
