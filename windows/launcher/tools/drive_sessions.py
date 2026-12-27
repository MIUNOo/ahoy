# SPDX-License-Identifier: AGPL-3.0-only
"""Click through the sessions of the real Ahoy window on a Mac, against stand-in services.

    swiftc -O -o /tmp/snap windows/launcher/tools/snap.swift
    python windows/launcher/tools/drive_sessions.py --snap /tmp/snap --out /tmp/drive

The launcher's own controller and page server run here, the two services are the stand-ins of the
tests (``tests/fakes``), and the page is loaded in the system WebKit and clicked by a script:

1. open the session from the list;
2. a new message arrives on the "task server" and appears in the open conversation;
3. Allow on the waiting request: the stand-in records that the answer came through the console
   door with the right token;
4. a second request appears; while the page still shows it, "the phone" answers it and the agent
   asks for something else; the click on Allow that follows must be refused as already answered,
   and the newer request must still be waiting, untouched.

The conversation also carries hostile text (markup, script, a ``javascript:`` link, a right-to-left
override, control characters, a very long line); the script checks that none of it became an
element or ran. Prints what it checked; exit code 0 = everything held. All data is made up.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
FAKES = HERE.parent / "tests" / "fakes"
for extra in (HERE.parent / "src", REPO / "task_server" / "src", REPO / "voice_gateway" / "src", FAKES, HERE.parent / "tests"):
    sys.path.insert(0, str(extra))

from ahoy_launcher import app, control, envfile, procs, uiserver  # noqa: E402
from ahoy_launcher.paths import BuildInfo, Paths  # noqa: E402
from fake_tasks import FakeTasks  # noqa: E402

HOSTILE = [
    "<script>window.__pwned = 1</script>",
    "<img src=x onerror=\"window.__pwned = 2\">",
    "[docs](javascript:window.__pwned=3) and <a href=\"javascript:window.__pwned=4\">a link</a>",
    "rm -rf build \u202e// txt.yfirev-ot-efas",
    "bell\x07 escape\x1b[31m null\x00 end",
    "long:" + "A" * 6000,
]

STEPS = r"""
(async () => {
  const log = {};
  window.__stepsResult = log;
  const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
  const until = async (probe, seconds, what) => {
    const end = Date.now() + seconds * 1000;
    while (Date.now() < end) { const found = probe(); if (found) return found; await sleep(100); }
    throw new Error("waited in vain for: " + what);
  };
  const q = (selector) => document.querySelector(selector);
  const text = () => document.getElementById("app").textContent;
  try {
    // 1. the list, then the session
    if (q('[data-id="tab-sessions"]')) q('[data-id="tab-sessions"]').click();
    const row = await until(() => q('[data-id="s-s1"]'), 20, "the session in the list");
    log.row = row.textContent;
    row.click();
    await until(() => text().includes("Looking at the test."), 20, "the conversation");
    log.opened = true;
    // hostile text arrived as text
    log.hostileShown = text().includes("<script>window.__pwned = 1</script>") && text().includes("<U+202E>")
      && text().includes("<U+0007>") && text().includes("<U+001B>");
    log.rawOverride = text().includes("\u202e");
    log.elements = document.querySelectorAll("#app script, #app img, #app a, #app iframe, #app [href], #app [onerror]").length;
    // 2. a new message arrives while the conversation is open
    await until(() => text().includes("NEW-MESSAGE-WHILE-OPEN"), 30, "the new message");
    log.newMessage = true;
    // 3. Allow on request A
    const allowA = await until(() => { const b = q('[data-id="allow-reqA"]'); return b && !b.disabled ? b : null; }, 20, "Allow for A");
    log.commandA = q("pre.reqtext").textContent;
    allowA.click();
    await until(() => !q('[data-id="allow-reqA"]'), 20, "A to go away");
    log.allowedShown = text().includes("Allowed");
    // 4. request B appears; freeze what the page knows; the phone answers B; click Allow on B
    const allowB = await until(() => { const b = q('[data-id="allow-reqB"]'); return b && !b.disabled ? b : null; }, 30, "Allow for B");
    log.commandB = q("pre.reqtext").textContent;
    const realFetch = window.fetch;
    let frozen = true;
    window.fetch = async (url, options) => {
      while (frozen && (!options || options.method !== "POST")) await sleep(50);
      return realFetch(url, options);
    };
    await sleep(9000);                       // meanwhile "the phone" answers B and request C arrives
    q('[data-id="allow-reqB"]').click();     // the click on what is still on screen
    frozen = false;
    await until(() => text().includes("Already answered"), 20, "the already-answered notice");
    log.staleShown = true;
    await until(() => q('[data-id="allow-reqC"]'), 20, "request C on screen");
    log.commandC = q("pre.reqtext").textContent;
    log.pwned = window.__pwned === undefined ? null : window.__pwned;
  } catch (error) {
    log.error = String(error);
  }
  window.__stepsDone = true;
})();
"""


def session(status: str, waiting: int) -> dict:
    return {"id": "s1", "title": "Fix the login test " + HOSTILE[0], "workdir": "D:\\code\\acme-web", "status": status,
            "last_active_at": "2027-01-15T08:00:00+00:00", "pending_permissions": waiting, "unread_reports": 0,
            "provider_name": "Claude", "model_label": "Sonnet 4.5"}


def request(rid: str, command: str) -> dict:
    return {"request_id": rid, "task_id": "t1", "session_id": "s1", "kind": "confirm", "tool": "Bash",
            "tool_use_id": "u-" + rid, "description": f"run the command {command}", "input": {"command": command},
            "question": "", "options": [], "dropped": 0, "plan_text": None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--snap", required=True, help="the compiled snap.swift")
    parser.add_argument("--out", required=True, help="folder for the final screenshot")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    from conftest import ScriptedConsole, free_port

    with tempfile.TemporaryDirectory(prefix="ahoy-drive-") as tmp:
        paths = Paths(Path(tmp) / "ahoy-home")
        paths.ensure()
        # The stand-in services, started by the real controller (as tests/conftest.py does).
        import os

        os.environ["PYTHONPATH"] = str(FAKES)
        procs.interpreter_args = lambda: [sys.executable]
        procs.SERVICE_SPECS = (procs.ServiceSpec("task-server", "task service", "ahoy_fake_service task"),
                               procs.ServiceSpec("ws-gateway", "gateway", "ahoy_fake_service gateway"))
        procs.REMOTE_SPEC = None
        real_start = procs.start_service

        def start(paths_, spec, **kwargs):
            module, role = spec.module.split()
            return real_start(paths_, spec, argv=[sys.executable, "-m", module, role], **kwargs)

        procs.start_service = start
        ports = {"task": free_port(), "ws": free_port()}
        envfile.set_values(paths.env_file, {
            "WS_AUTH_TOKEN": "made-up-secret-" + "x" * 24, "WS_HOST": "0.0.0.0", "WS_PORT": str(ports["ws"]),
            "TASK_SERVER_HOST": "127.0.0.1", "TASK_SERVER_PORT": str(ports["task"]),
        })
        tasks = FakeTasks(paths.root)
        events = [{"seq": 1, "kind": "user_instruction", "payload": {"text": "Fix the login test. " + HOSTILE[2]}},
                  {"seq": 2, "kind": "assistant_text", "payload": {"text": "Looking at the test.\n" + "\n".join(HOSTILE)}},
                  {"seq": 3, "kind": "tool_use", "payload": {"name": "Bash", "tool_use_id": "u1", "input": {"command": HOSTILE[3]}}},
                  {"seq": 4, "kind": "tool_result", "payload": {"tool_use_id": "u1", "content": "\n".join(HOSTILE)}}]
        tasks.save({"sessions": [session("waiting", 1)], "tasks": [], "events": {"s1": events},
                    "requests": [request("reqA", "rm -rf tests/__snapshots__/login")]})

        console = ScriptedConsole(interactive=False)
        ctx = app.Context(paths=paths, console=console, build=BuildInfo("0.1.0", "7", "abc1234"), picker=lambda: None,
                          open_browser=False, detect=lambda *a: [], network_category=lambda: "Private", start_timeout=30.0)
        controller = control.Controller(ctx)
        controller.start_worker()
        controller.request("start")
        deadline = time.monotonic() + 40
        while controller.phase != "running" and time.monotonic() < deadline:
            time.sleep(0.1)
        if controller.phase != "running":
            print("the stand-in services did not start")
            return 1
        server = uiserver.UiServer(controller, lang="en")
        server.start()
        token = tasks.token_file.read_text(encoding="utf-8").strip()
        steps = Path(tmp) / "steps.js"
        steps.write_text(STEPS, encoding="utf-8")
        target = out / "drive-sessions-final.en.light.png"
        done: dict = {}

        def browser() -> None:
            done["run"] = subprocess.run([args.snap, server.window_url(), str(target), "470", "724", "2", str(steps)],
                                         capture_output=True, text=True, timeout=170, check=False)

        thread = threading.Thread(target=browser, daemon=True)
        thread.start()

        def seen() -> list[dict]:
            try:
                return [json.loads(line) for line in tasks.seen.read_text(encoding="utf-8").splitlines() if line.strip()]
            except OSError:
                return []

        def wait(probe, seconds: float, what: str) -> bool:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if probe():
                    return True
                time.sleep(0.1)
            print(f"the driver waited in vain for: {what}")
            return False

        ok = True
        try:
            # 2. once the page has the conversation open, a new message arrives
            ok &= wait(lambda: any(entry["path"] == "/sessions/s1/transcript" for entry in seen()), 60, "the page to open the session")
            time.sleep(2.5)
            scenario = tasks.load()
            scenario["events"]["s1"].append({"seq": 5, "kind": "assistant_text", "payload": {"text": "NEW-MESSAGE-WHILE-OPEN"}})
            tasks.save(scenario)
            # 3. the page clicks Allow on A; then B arrives
            ok &= wait(lambda: any(entry["request"] == "reqA" for entry in tasks.decisions()), 60, "the answer to A")
            scenario = tasks.load()
            scenario["requests"] = [request("reqB", "npm run build")]
            scenario["sessions"] = [session("waiting", 1)]
            tasks.save(scenario)
            # 4. the page freezes its polling once it shows B: when the task server has not been
            #    asked for 4 seconds, "the phone" answers B and the agent asks for C
            ok &= wait(lambda: any(entry["path"] == "/permissions" and entry["at"] > time.time() - 1 for entry in seen()), 20, "polling")
            time.sleep(1.0)
            ok &= wait(lambda: seen() and time.time() - seen()[-1]["at"] > 4.0, 60, "the page to hold still on B")
            tasks.decide("reqB", "allow", "phone")
            scenario = tasks.load()
            scenario["requests"] = [request("reqC", "git push --force origin main")]
            scenario["sessions"] = [session("waiting", 1)]
            tasks.save(scenario)
            thread.join(170)
        finally:
            run = done.get("run")
            said = console.text
            decisions = tasks.decisions()
            remaining = [item["request_id"] for item in tasks.load()["requests"]]
            token_seen = [entry for entry in seen() if entry["token"]]
            server.stop()
            controller.shutdown()

        if run is None or run.returncode != 0:
            print("the page could not be driven:", (run.stderr.strip() if run else "no result"))
            return 1
        log = json.loads(run.stdout.strip().splitlines()[-1]) if run.stdout.strip() else {}
        checks = {
            "the script ran to its end": "error" not in log and log.get("staleShown") is True,
            "the session opened from the list": log.get("opened") is True,
            "a new message appeared while the conversation was open": log.get("newMessage") is True,
            "hostile text is shown as text, with hidden characters made visible":
                log.get("hostileShown") is True and log.get("rawOverride") is False,
            "no element, link or picture was made from conversation text": log.get("elements") == 0,
            "no script from the conversation ran": log.get("pwned") is None,
            "the whole command was on screen before Allow": log.get("commandA") == "rm -rf tests/__snapshots__/login",
            "Allow for A reached the task server through the console door, once":
                [entry for entry in decisions if entry["request"] == "reqA"]
                == [{"request": "reqA", "decision": "allow", "door": "console", "status": 200}],
            "B was answered by the phone only": [entry["door"] for entry in decisions if entry["request"] == "reqB"] == ["phone"],
            "the stale click approved nothing else: C still waits": remaining == ["reqC"]
                and not any(entry["request"] == "reqC" for entry in decisions),
            "the page then showed C, not approved": log.get("commandC") == "git push --force origin main",
            "the console token went only to the console door (never with a read)": token_seen == [],
            "the token is not in the launcher's log": token not in said,
            "the launcher logged one approval": said.count("Request allowed on this computer.") == 1,
        }
        for what, held in checks.items():
            print(("ok: " if held else "FAILED: ") + what)
        if "error" in log:
            print("script error:", log["error"])
        print(f"screenshot: {target}")
        return 0 if ok and all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
