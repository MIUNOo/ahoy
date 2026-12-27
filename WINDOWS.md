# Ahoy on Windows (experimental)

The computer side of Ahoy is two Python services: the WebSocket gateway
(`voice_gateway`) and the task service (`task_server`), which runs Claude Code or
Codex. They were written for macOS. This page describes the Windows port: an
installer for Windows 10/11 (x64) that needs no Python on the computer, a small
app with one window and a tray icon that starts the services, manages the
folders the agent may work in and shows the pairing code, and the Windows rules
of the two safety boundaries.

## Install

You need Windows 10 or 11 (x64) and Claude Code or the Codex CLI, installed and
signed in. Ahoy does not include either: install one yourself before or after
Setup (the **Agent** section of the window shows the commands). You do not need
Python, Git or administrator rights. The installer is a test build and is
**not code-signed**.

1. Download the installer, the file named `Ahoy-Setup-<version>-<build>-<commit>.exe`,
   from the [latest release](https://github.com/MIUNOo/ahoy/releases/latest)
   and run it. Windows SmartScreen shows
   "Windows protected your PC" because the file is unsigned: choose **More
   info**, then **Run anyway**. (If your browser held the download back, choose
   Keep.) Setup installs for your account only and adds an **Ahoy** folder to
   the Start Menu. On the **Select Destination Location** page you can choose
   the folder for the program; the suggestion is
   `%LOCALAPPDATA%\Programs\Ahoy`. See "Choosing the install folder" below.
2. Start **Ahoy** from the Start Menu (Setup offers to do it). The Ahoy window
   opens and an Ahoy icon appears near the clock. No console window opens. The
   services start at once; the top of the window says **Starting…**, then
   **Running**.
3. The window has two tabs, **Sessions** and **Settings**. Until the three
   things under **Getting Started** are done it opens on **Settings**, with
   that list at the top; afterwards it opens on **Sessions** and the list is
   gone (**⋯ › Show Getting Started** brings it back).
   - **Choose a project folder.** A normal Windows folder dialog opens (it may
     be behind the window). Choose the folder of one project. The agent can
     read and change files only inside the folders listed under **Allowed
     folders**. A drive, your user folder, `AppData`, Windows and Program Files
     are refused, and the window says why; Documents, Desktop and other wide
     folders are added only after you press **Allow the Whole Folder**. Ahoy
     restarts its services by itself when the list changes.
   - **Install and sign in to Claude Code or Codex.** The **Agent** section
     says what Ahoy found and shows the command to install or sign in. Press
     **Check Again** afterwards. Ahoy runs without an agent, but tasks fail.
     Neither agent is part of Ahoy: until you install one, the section says
     **not installed** (see "Which Claude Code and Codex run").
   - **Pair your iPhone.** **Show Code** shows the pairing code in the window.
     With the iPhone on the same Wi-Fi, scan it with the Camera and tap the Ahoy
     link. The code contains the connection token: do not photograph or share
     it. It is not written to disk. The step is ticked when the iPhone has
     connected once.
4. When Windows Firewall asks whether **Python** may accept connections, choose
   **Allow** for private networks. Ahoy cannot add the rule itself, because it
   runs without administrator rights. If no question appears and the iPhone
   cannot connect, open PowerShell **as administrator** and run:

   ```powershell
   New-NetFirewallRule -DisplayName "Ahoy gateway" -Direction Inbound -Protocol TCP -LocalPort 8092 -Action Allow -Profile Private
   ```

   The rule is for private networks. If Windows treats your Wi-Fi as a public
   network, set it to Private (Settings › Network & internet › Wi-Fi › your
   network). The same help is under **iPhone cannot connect?** next to the
   pairing code, which also warns when it sees a public network.

The window:

| Part | What it does |
| --- | --- |
| **Sessions** tab | The sessions of the task service: title, folder, state, when it was last active, and the agent and model. See "Sessions" below. |
| **Settings** tab | Getting Started, Allowed Folders and Agent. A number on the **Sessions** tab says how many sessions wait for your approval while you are here. |
| Status row | Running, starting, stopped or failed. **Stop** stops the services (the iPhone cannot connect); **Start** starts them again. When a service cannot start, the window names it, shows the last lines of its log and a **Retry** button; a port that is already in use is named. |
| Allowed Folders | **Add** opens the folder dialog; **Remove** asks once, in the window. |
| Agent | Whether Claude Code and Codex are installed and signed in; **Check Again** looks again. When the installed Codex is too old for the newest models, it says which version is needed and how to update (OpenAI offers a model only to a Codex that is new enough, so an old one does not list it on the iPhone). |
| iPhone | On both tabs. Whether an iPhone is connected right now, and **Show Code**. The name of the iPhone is not shown: the iPhone does not send one. |
| Remote service | On the Settings tab while Ahoy runs. **online**, **coming online…** or **not running**: whether the iPhone can also connect from other networks. See "Away from home". |
| **⋯** | **Start at Sign-In** (off unless you switch it on; it starts Ahoy with only the tray icon), **Notify me when a session needs approval** (on unless you switch it off), **Open Log Folder**, **Show Getting Started**, **About Ahoy** (version, build, commit), **Quit Ahoy**. |

Closing the window with ✕ does **not** stop Ahoy: it keeps running so that the
iPhone can reach the computer, and the first time a notice near the clock says
so. Click the tray icon to open the window again; right-click it for **Open
Ahoy**, the state, and **Quit Ahoy**. Starting **Ahoy** from the Start Menu
while it runs brings the window back. Only **Stop** (the services) and **Quit
Ahoy** (the services and the tray icon) stop anything; both also end a running
agent. The window is in English or Simplified Chinese, following the Windows
display language (see "Language").

### Sessions

Sessions are started on the iPhone; the window shows them and lets you answer
the agent's requests for approval at the computer.

- **The list.** The states are the task service's own, in the words of the
  iPhone app: **Needs approval**, **Running**, **New report** (a
  result you have not looked at on the iPhone), **Failed** (the last task of the
  session ended with an error) and **Idle**. Sessions that wait for your
  approval come first, then the most recently active. Archived sessions are not
  listed.
- **One session.** Click a session to read its conversation: what you said,
  what the agent answered, and its tool calls, each as one line with its most
  telling argument (the command, the file), as on the iPhone. A tool's output is
  one line that **Show more** opens. New lines appear while the session is
  open (the window asks every 1.5 seconds). **Back**, or Esc, returns to the
  list. Everything is plain text: nothing in a conversation is a link, a
  picture or formatting, and characters that could make a command look like
  something else (right-to-left overrides, control characters) are shown as
  `<U+202E>`.
- **Allow / Deny.** When the agent waits for your approval, the request is
  shown under the conversation: the tool, the same sentence the iPhone shows,
  the folder, and every argument in full (a long command scrolls inside its
  box, and the window says how many lines it has). **Allow** lets that one
  action run; **Deny** stops the task, as on the iPhone. The buttons work a
  moment after a request appears, not at once. The iPhone shows the result like
  an answer given on the iPhone. If the request was answered on the iPhone, timed
  out or was replaced before your click arrived, the window says **Already
  answered** and nothing is approved. A plan is approved or rejected the same
  way. A question with several options, and a request too long to show in full
  (over 200,000 characters), cannot be allowed here: answer on the iPhone.
- **Stop Session.** A session that is running or needs approval has a **Stop
  Session** button. The window asks once, in the page: **Stop Session** or
  **Keep It Running**. Stopping does what "hold to interrupt" does on the
  iPhone: the agent stops at its current step, a request that was waiting is
  denied, and tasks that were queued in that session are dropped. Files it
  already changed stay as they are. The iPhone shows the session stop. If
  there was nothing left to stop (it had finished, or was stopped on the
  iPhone), the window says **Nothing to stop**.
- **A notice when a session needs approval.** While the window is closed or
  behind other windows, a notice at the Ahoy icon near the clock says
  "*session title* needs your approval" and names the tool. It never shows the
  command or the file: a notice can appear on a locked screen. Click it to
  open the window on that session. One notice per request; none for a request
  that was answered on the iPhone within a few seconds, and none while the
  window is in front. Switch it off under **⋯**.
- **Not in the window**: typing or speaking instructions, starting, renaming,
  pinning or archiving a session, "always allow in this session", choosing a
  model, pictures, file changes line by line. Use the iPhone for these.
  Reading a session here does not mark its report as read.

Start Menu entries: **Ahoy**, **Ahoy (console)** and **Uninstall Ahoy**.
**Ahoy (console)** runs the same services in a console window with key presses
(`P` pairing code in the browser, `T` code in the window, `F` folders, `L` log
folder, `R` restart, `Q` stop and close). It is there for troubleshooting: it
prints everything it does. Only one copy of Ahoy runs at a time, window or
console.

Where things are:

| What | Where |
| --- | --- |
| The program (its own Python, the services, the launcher) | The folder you chose in Setup; `%LOCALAPPDATA%\Programs\Ahoy` unless you changed it |
| Your settings (`.env`: the connection token, the folder list) | `%LOCALAPPDATA%\Ahoy\.env` |
| The remote service's private key and status (`iroh.key`, `iroh-status.json`) | `%LOCALAPPDATA%\Ahoy\data\iroh` |
| The services' data (task history, console token) | `%LOCALAPPDATA%\Ahoy\data` |
| Log files (`launcher.log` is what the launcher did) | `%LOCALAPPDATA%\Ahoy\logs` |
| What the window remembers (three yes/no facts) and its browser profile | `%LOCALAPPDATA%\Ahoy\ui.json`, `%LOCALAPPDATA%\Ahoy\run\window-profile` |

Installing a newer version replaces the program and keeps your settings, so the
iPhone stays paired. **Uninstall Ahoy** stops Ahoy and removes the program
and the "start at sign-in" entry. It then asks whether to delete `%LOCALAPPDATA%\Ahoy` as well; the
default is No, and a silent uninstall never deletes it. Delete that folder
yourself to remove the connection token, the folder list, the task history and
the logs.

You can add other options from `.env.example` to `%LOCALAPPDATA%\Ahoy\.env`; the
launcher keeps lines it does not manage. Do not put a folder into `ALLOWED_DIRS`
by hand unless you mean it: the launcher checks folders, the file does not.

### Choosing the install folder

Setup asks where to put the program the first time you install Ahoy. Only the
program goes there. Your settings and data (the connection token, the list of
allowed folders, the task history, the logs) are always in
`%LOCALAPPDATA%\Ahoy`, whatever you choose; Setup says so on the page.

- **Any folder your account can write to**: another drive (`D:\Apps\Ahoy`), a
  name with spaces or Chinese characters. Setup never asks for administrator
  rights. If you choose a folder your account cannot write to (for example
  under `C:\Program Files`), it says so and lets you choose again; it does not
  elevate.
- **A new or empty folder.** Setup refuses a folder that already has other
  files in it, because it replaces the `python` folder inside the install
  folder on every install. It also refuses the settings folder.
- **Installing again uses the same folder.** When Ahoy is installed already,
  Setup does not ask: it installs over that copy and shows its folder on the
  **Ready to Install** page. A silent install (`/DIR=...`) over an existing
  copy also stays where Ahoy is, so there are never two copies. To move Ahoy,
  uninstall it and install again; your settings are kept.
- **Uninstalling** removes what Setup installed and the `python` folder. It
  does not delete other files you may have put into the install folder.
- **The agent cannot work in the install folder**, wherever it is: **Add**
  refuses it ("This is the folder Ahoy itself is installed in"), a session
  cannot use it as its folder, and the agent's file tools are refused inside
  it even when a folder around it is allowed. If you install Ahoy inside a
  project tree (`D:\code\tools\Ahoy`), the tree itself (`D:\code`) can still be
  an allowed folder and works as before; only the Ahoy folder inside it is
  closed. Shell commands are not parsed for paths (see "Command review"), so
  this does not stop a command that the user approved from writing there:
  keep Ahoy out of your project folders if you can.
- A silent install: `Ahoy-Setup-....exe /VERYSILENT /CURRENTUSER /DIR="D:\Apps\Ahoy"`.
  A folder that Setup refuses ends a silent install with exit code 7 and
  nothing installed; the reason is in the Setup log (`/LOG=file`).

### Away from home: the remote service (experimental)

Ahoy starts a third program next to its two services: the remote service
(`voice_gateway.iroh_bridge`, log file `iroh-bridge.log`). Through it the iPhone
reaches the computer when they are not on the same network, for example on
mobile data. It uses [iroh](https://github.com/n0-computer/iroh), like the
remote service on the Mac: the connection is encrypted between the iPhone and
the computer, direct when the networks allow it and through a relay otherwise.
**It has not been tried on a real Windows computer yet.**

- **Pairing.** While the remote service runs, the pairing code also carries the
  computer's remote id. An iPhone that was paired before (or while the service
  was not running) does not know the id: press **Show Code** and scan once
  more. Scan at home; away from home the iPhone then connects by itself.
- **The connection token is still required.** The remote service only passes
  data on to the gateway, which checks the token as on the local network. The
  service refuses to start when no token is set.
- **Ahoy does not depend on it.** If it cannot run, sessions, approval and
  pairing on the same Wi-Fi work as before, and the pairing code carries no
  remote id. If it stops, Ahoy starts it again after a pause (5 seconds, then
  longer).
- **The private key** decides the remote id. It is made on the first start, is
  readable by your Windows account only and is never logged. If you delete it,
  the id changes and every iPhone has to scan the code again.
- **Relays.** The public relays of the iroh project are used unless you set
  `IROH_RELAY_URL=https://your-relay` in `%LOCALAPPDATA%\Ahoy\.env`. Restart
  Ahoy and scan the code again after changing it.
- No firewall rule is needed for it. A network that blocks outgoing UDP makes
  the connection use a relay.

### Away from home: Tailscale (fallback)

If the remote service does not work for you: with Tailscale
on the computer and on the iPhone, the iPhone can reach the computer from
anywhere, but it needs a pairing code with the computer's MagicDNS name. The
code in the window always carries the computer's LAN address, and the iPhone
does not accept a raw Tailscale address (`100.x`). While Ahoy runs, in
PowerShell:

```powershell
& "$env:LOCALAPPDATA\Programs\Ahoy\python\python.exe" -I -m ahoy_launcher pair --host your-pc.tailnet-name.ts.net
```

Use your own install folder if you changed it. The code opens in your browser
as a local page, readable by your account only; the file is removed when Ahoy
stops. This path has not been tried on a real machine.

### Language

- **The window, the tray icon and its notices** follow the Windows display
  language: Simplified Chinese on a Chinese Windows, English everywhere else.
- **What the iPhone shows and says** follows the language of the iPhone app,
  which it tells the computer when it connects: spoken reports, requests for
  approval, errors, the names of models, effort levels and AI providers. An
  iPhone in English gets no Chinese. Texts say "computer" and "the Ahoy
  window" on Windows where they say "Mac" and "the Mac console" on macOS.
- **A request for approval** is described in the language of the iPhone that
  started the task, also when it is shown in the window.
- **Setup, the uninstaller and "Ahoy (console)"** are in English only.
- **The log files** are written for the developer, mostly in Chinese. The few
  lines a failed start usually ends with (no cloud speech set up, no allowed
  folder yet, the gateway refusing to start without a connection token) are
  written in English first. In an English window, the failure card leaves out
  routine log lines that are in Chinese and keeps warnings, errors and
  Python's own messages; the log folder has the complete files.

### Which Claude Code and Codex run

Ahoy starts a native program (`.exe`) and nothing else. It never runs a `.cmd`
or `.bat` file: Windows runs those through `cmd.exe`, which reads the whole
command line again, so a character in an argument (a model name, an address, a
session id) could become a command. npm installs `claude.cmd` and `codex.cmd`,
so for an npm install Ahoy reads that file, without running it, and starts the
program it would start.

Claude Code, in this order:

1. `CLAUDE_BIN` in `.env`, if you set it. Nothing else is tried.
2. Your own install, found the way a terminal finds `claude`: the folders of
   `PATH` in order, then the usual install folders (`%USERPROFILE%\.local\bin`
   for the native installer, `%APPDATA%\npm` for npm, Volta, Bun, pnpm, Scoop,
   WinGet). A `claude.exe` is used as it is. For `claude.cmd`, Ahoy uses
   `node_modules\@anthropic-ai\claude-code\bin\claude.exe` behind it.
3. Otherwise Claude Code is **not installed**. The **Agent** section says so
   and shows the install command (`irm https://claude.ai/install.ps1 | iex` in
   PowerShell); a Claude task started from the iPhone fails with the same
   advice. Install it, sign in (`claude auth login`), then press **Check
   Again**.

Ahoy does not include Claude Code. Claude Code is Anthropic's program; the
installer carries no copy of it, and the build fails if one is found in it.
(The `claude-agent-sdk` package for Windows carries a `claude.exe`; the
build removes it, and Ahoy never looks for it. In a source checkout, where
the package still has it, it is not used either, unless you point `CLAUDE_BIN`
at it yourself.) The **Agent** section shows the program that will really run.

Codex is found the same way. A `codex.exe` is used as it is. For npm's
`codex.cmd`, Ahoy starts the native `codex.exe` inside the package
(`node_modules\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe`,
or the older `...\codex\codex.exe`), with the two environment variables the
npm launcher sets.

If a `.cmd` is found but the program behind it is not (an old version, or npm
ran with `--ignore-scripts` or `--omit=optional`), the **Agent** section names
the file and shows the command that repairs it
(`npm install -g @anthropic-ai/claude-code`, or `npm install -g @openai/codex`).
Until then that agent is reported as **not installed**; Ahoy has nothing to
fall back on.

### How the window works, and what protects it

The window is a page that the launcher serves on this computer and shows in a
Microsoft Edge window without browser controls (`msedge --app=...`, with a
browser profile of its own). If Edge is not found, the page opens in your
default browser. The tray icon uses pywin32. Nothing new is installed.

A local page on a computer that runs coding agents must not be reachable by
web pages or other devices:

- The page server listens on `127.0.0.1` only, on a port chosen at each start.
- The window gets a one-time ticket in its address, valid for one request and
  two minutes. The page then carries a random key for this start of Ahoy and
  sends it in a request header on every call. It is not a cookie, so a web page
  in your browser cannot make the browser send it. Reloading the window makes
  it invalid: close it and open Ahoy again.
- Requests whose `Host` is not exactly `127.0.0.1:<port>` are refused (DNS
  rebinding), as are requests with a foreign `Origin`, and requests that change
  something without an `Origin`. There are no CORS headers.
- The page loads nothing from the network, and its content policy forbids it.
- A folder is added only through the folder dialog that the launcher opens on
  the computer. The page cannot send a path to add; it can only ask for the
  dialog, confirm the wide folder the dialog just returned, or remove a folder
  that is in the list.
- Sessions reach the page only through the launcher, which asks the task
  server on `127.0.0.1` and passes on plain text. Conversation text is written
  by an agent that reads files and web pages, so the page treats it as text and
  nothing else: no markup, no links, no pictures, nothing loaded.
- **Allow** and **Deny** name one request. The launcher answers a request only
  if it showed that request, in full, for that session, and if it is still the
  one waiting when the click arrives; otherwise nothing is approved. The answer
  goes to the task service's `POST /console/permissions/{id}`, which needs the
  console token (a file only your account can read), accepts it from this
  computer only and refuses requests that carry the marks of a browser or a
  proxy. The gateway never reads that token, so nothing the iPhone or the
  network sends can come in through that door. The iPhone's own Allow / Deny is
  unchanged and goes through the gateway as before; both answer the same
  waiting request, and whoever is first wins.
- **Stop Session** names one session, and only one the task service listed to
  this window. It goes to `POST /console/sessions/{id}/cancel`, through the
  same door as Allow and Deny (console token, this computer only, no browser
  or proxy marks).
- The check behind the tray notice asks the task service on `127.0.0.1` every
  three seconds while Ahoy runs, and not at all while it is stopped. It reads
  which requests wait and the title of a session; no command or file name
  leaves the launcher that way, and `launcher.log` records only that a notice
  was shown.
- The connection token and the console token are never in the page, in an
  address or in a log. The pairing code is sent to the window as a grid of
  squares when you ask for it and is not stored.

The installer is built by `.github/workflows/windows-installer.yml`
(`windows/build-installer.ps1`): python-build-standalone CPython 3.12 and every
package pinned by sha256, the same versions as the macOS bundle. The Claude Code
program inside the `claude-agent-sdk` package is removed, as on macOS, and the
build's scan of the files (`windows/scan-bundle.py`) fails if a `claude.exe` is
left. The same
workflow installs it on the runner, starts it without a person, checks both
services and the pairing page, stops it, starts the window launcher with a
stand-in for the browser, checks its page server and the rules above, a second
start, Quit and "start at sign-in", and uninstalls it
(`windows/smoke-installer.ps1`, `windows/check-ui.py`). All of that runs from a
chosen install folder with a space and Chinese characters in its name, outside
the user profile. It then checks the folders Setup must refuse (not writable,
other files in it, the settings folder), an install to the default folder, and
an install over it that asks for another folder and must stay where it is. It also makes a session
on the real task service and checks that the window's list shows it, and that
the sessions are answered only with the window's key.

## Status

Works, and is covered by tests on a Windows runner (`.github/workflows/windows.yml`
and `windows-installer.yml`):

- Both services start, answer, and stop cleanly on Ctrl+C or when the launcher
  asks them to.
- The installer: per-user install into a chosen folder (space and Chinese
  characters in the name, another drive than the profile) and into the default
  folder, start, stop with no process left behind, reinstall keeping the
  settings and the folder, the folders Setup refuses, uninstall.
- The launcher: first-run settings, folder choice through the allowlist check,
  one copy at a time, the pairing page, legible failures.
- The window launcher: it starts without a console window, its page server and
  every rule under "How the window works", start/stop/restart and failures,
  adding and removing folders, a second start, Quit, start at sign-in and its
  removal by the uninstaller.
- Sessions in the window: the list and its states, a conversation, Allow,
  Deny and Stop Session through the console token against the real task
  service, the request that was answered elsewhere first, which requests get a
  tray notice (once each, not when answered at once, not with the window in
  front, not when switched off), and hostile text (markup, `javascript:`
  links, right-to-left overrides, control characters, very long lines).
- Finding the `claude` / `codex` program: a native `.exe`, the program behind
  npm's `.cmd` file, and "not installed" when there is neither or the npm
  install is incomplete. The tests start native stand-in programs through the
  real `claude-agent-sdk` start-up code, and run `--version` of a real
  `claude.exe` found the way a user's install is found. No batch file is run
  anywhere.
- A fresh install on a computer without Claude Code: both services start, and
  the window and the console report Claude Code as not installed, with the
  install command. The installed files contain no `claude.exe`.
- The sign-in flow, and stopping a command together with the processes it
  started.
- Secrets in the Windows Credential Manager.
- The folder allowlist and the command review (see "Safety rules" below).
- The pairing code in the terminal.

Not verified on a real Windows machine (the tests use stand-in programs and a
runner where nobody looks at the screen): a real `claude` or `codex` session
end to end (the layout of the real npm packages was read from the packages
themselves, Claude Code 2.1.346 and Codex 0.177.3, but no real npm install was
run), sign-in in a browser, scanning the code with a phone, the remote service
(an iPhone on mobile data, sleep and network changes, antivirus programs), the Windows
Firewall prompt and the SmartScreen warning. Of the window: how the Edge
window, the tray icon, its menu and its notice look and behave, the folder
dialog opened from the window, bringing the window to the front, and scaling
on high-resolution screens, and a session of a real agent in the Sessions tab
(the tests use made-up sessions and requests). Of the tray notice: that
Windows shows it, how it looks, that a click on it opens the session, and
whether Focus Assist or a full-screen app holds it back. Of Setup: the
**Select Destination Location** page as a person sees it (the note about the
settings folder, the messages for a refused folder); the runner only installs
silently. The page itself was checked in a
browser engine on macOS, in both languages, light and dark
(`windows/launcher/tools/ui_preview.py` renders every state to PNG files;
`windows/launcher/tools/drive_sessions.py` clicks through a session, an Allow
and an already answered request against stand-in services).

Not there yet:

- Approving the iPhone's requests for a folder from the computer, and AI
  provider settings. The local management API exists; nothing on Windows calls
  it yet. Allowed folders come from `ALLOWED_DIRS`, which the launcher manages.
- In the Sessions tab: everything listed under "Not in the window" above.
- Code signing, automatic updates.
- The name of the paired phone (the iPhone does not send one), and a list of
  paired iPhones.
- A firewall rule. You allow the port by hand (see step 4 of "Install").
- Sending images from the agent to the iPhone (it uses `sips`, a macOS tool).
- Log rotation while the service runs (logs rotate only at start).
- Setup and the console launcher in Chinese (see "Language"). Moving an
  installed copy to another folder without uninstalling it.

## Run from source

For development, or if you do not want the installer. You need Windows 10 or 11
(x64), Python 3.12, Git, and Claude Code or the Codex CLI installed and signed in.

1. Create the environment. In PowerShell, in the repository folder:

   ```powershell
   py -3.12 -m venv .venv
   .venv\Scripts\python -m pip install -e "voice_gateway[dev]" -e "task_server[dev]" onnxruntime
   ```

2. Create `.env` from the template and set three values:

   ```powershell
   Copy-Item .env.example .env
   .venv\Scripts\python -c "import secrets; print('WS_AUTH_TOKEN=' + secrets.token_urlsafe(32))"
   ```

   Put the printed `WS_AUTH_TOKEN=...` line into `.env`. Set
   `TASK_SERVER_HOST=127.0.0.1`, and set `ALLOWED_DIRS` to the project folders
   the agent may work in, separated by `;`, for example
   `ALLOWED_DIRS=C:\Users\alice\code\my-project`.

3. Optional: store API keys for other AI providers. They are not read from
   `.env`; they go into the Credential Manager (you can see and delete them
   under Control Panel › Credential Manager › Windows Credentials). The command
   asks for the value without showing it:

   ```powershell
   .venv\Scripts\python -m task_server.keystore set provider deepseek
   .venv\Scripts\python -m task_server.keystore status
   ```

4. Start the two services, each in its own PowerShell window. Stop a service
   with Ctrl+C.

   ```powershell
   .venv\Scripts\python -m task_server
   ```

   ```powershell
   .venv\Scripts\python -m voice_gateway.ws_server
   ```

5. Allow the gateway port through the firewall. The first time the gateway
   starts, Windows may ask whether Python may accept connections: allow it for
   private networks. If no prompt appears, add the rule yourself in an
   administrator PowerShell:

   ```powershell
   New-NetFirewallRule -DisplayName "Ahoy gateway" -Direction Inbound -Protocol TCP -LocalPort 8092 -Action Allow -Profile Private
   ```

   Only the gateway port (8092) needs to be reachable. Keep the task service on
   `127.0.0.1`.

6. Pair the iPhone. With the iPhone on the same Wi-Fi:

   ```powershell
   .venv\Scripts\python -m voice_gateway.pair
   ```

   Scan the code with the iPhone camera. The output contains the connection
   secret, so do not run it where others can see the screen. If the camera does
   not read the code, try `--style blocks --invert` or `--style ascii`. If the
   address is wrong (several network adapters), pass `--host 192.168.1.20`.

7. Optional: the remote service. Install its library and run it in a third
   PowerShell window:

   ```powershell
   .venv\Scripts\python -m pip install -e "voice_gateway[remote]"
   .venv\Scripts\python -m voice_gateway.iroh_bridge
   ```

   `python -m voice_gateway.pair` does not put the remote id into its code; the
   launcher does (`python -m ahoy_launcher`).

## Run the tests

```powershell
cd voice_gateway; ..\.venv\Scripts\python -m pytest -q; cd ..
cd task_server; ..\.venv\Scripts\python -m pytest -q --basetemp=C:\ahoy-test-tmp; cd ..
cd windows\launcher; ..\..\.venv\Scripts\python -m pytest -q --basetemp=C:\ahoy-test-tmp-launcher; cd ..\..
```

Two things differ from macOS:

- Set `PYTHONUTF8=1` (`$env:PYTHONUTF8 = "1"`). Some test helpers write files
  in the system code page. The services themselves do not need it.
- Give `task_server` and the launcher a `--basetemp` outside your user profile. pytest's default
  temporary folder is inside `AppData`, which the allowlist refuses on purpose.

`scripts\windows-smoke.ps1` starts both services with a throwaway
configuration, checks them, and stops them.

## Safety rules on Windows

The two boundaries are the same as on macOS. Only their tables are different.

### Allowed folders

The iPhone can ask for a folder; it can never add or approve one. Adding and
approving need the local console token, which only a program on this computer
can read (`data\console_token`, restricted to your account). That rule is
unchanged. On Windows the file permissions are set through the access control
list, because permission bits mean nothing there.

A folder is judged by its real path, after links and junctions are followed
and short names (`PROGRA~1`) are expanded. Comparison ignores case.

| Folder | Result |
| --- | --- |
| A drive root (`C:\`, `D:\`) | refused |
| Your profile folder and everything above it (`C:\Users`) | refused |
| `C:\Windows`, `Program Files` (both), `ProgramData`, the recycle bin and other system folders, on any drive | refused, with everything inside |
| Other users' profiles, including `Public` | refused, with everything inside |
| `AppData`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker` in your profile | refused, with everything inside |
| The folder Ahoy is installed in, wherever you put it | refused, with everything inside; the agent's file tools are refused there even inside an allowed folder |
| Network paths that point back at this computer, administrative shares (`C$`), WSL file systems | refused |
| Documents, Desktop, Downloads, Pictures, Music, Videos, OneDrive (also when redirected elsewhere), any folder directly in your profile, the root of a network share | "broad": needs a second confirmation on the computer |
| Anything else | allowed |

Spellings that could mean something else than they look are refused outright:
device paths (`\\.\`, `\\?\Volume{...}`), alternate data streams (`folder:name`),
names ending in a dot or a space, reserved device names (`NUL`, `COM1`),
relative paths, and short names that could not be expanded.

### Command review

Commands fall into three groups, as on macOS: run without asking, ask the
user, refuse. On Windows the agent may send PowerShell or cmd commands, which
the review does not fully parse. The rule for this stage is that anything it
does not clearly understand is asked, never run without asking.

Refused always, even in auto-approve mode:

- Disk tools: `format X:`, `diskpart`, `Format-Volume`, `Clear-Disk`,
  `Initialize-Disk`, `Remove-Partition`, `bcdedit`, `vssadmin delete`,
  `wbadmin delete`, `cipher /w`.
- `Stop-Computer`, `Restart-Computer`, `shutdown`.
- `reg delete`, and `Remove-Item` / `Remove-ItemProperty` on registry drives.
- Recursive deletion of a broad location with `Remove-Item` or its aliases
  (also `rm -rf` in Git Bash): a drive root, a top-level folder of a drive,
  system folders, your profile down to the Documents level, `..`, `~`,
  `$env:USERPROFILE` and similar variables.
- `rd /s /q` and `del /s`, whatever the target; `rd /s` on a broad location.
- `takeown`, `icacls`, `cacls`, `Set-Acl` on a broad location.
- Download and run: `iex` / `Invoke-Expression` together with a download
  command, `curl ... | powershell`, `mshta http...`, `regsvr32 /i:http...`.
- Commands that hide what they do: `powershell -EncodedCommand` (and its short
  forms), `FromBase64String` together with `iex`.
- Turning off protection: `Set-MpPreference -Disable...`,
  `netsh advfirewall ... state off`.

Run without asking, for Codex: only a command that can be unwrapped from a
known shell wrapper (`powershell -Command`, `cmd /c`, `bash -lc`), contains
nothing but letters, digits and `_ . / \ = , + - ~`, names no absolute path, no
`..` and no home folder, and matches the existing list of read-only commands
(`git status`, `git diff`, `ls`, `cat`, `pytest` and so on). Codex's own
"this is read-only" verdict is not trusted on Windows. For Claude Code the
`Bash` tool keeps its existing list, and the `PowerShell` tool is always asked.

Not covered. These are asked, not refused, so in auto-approve mode they run:

- Damage done through variables, aliases, script files, .NET calls
  (`[IO.Directory]::Delete`), WMI/CIM, or `Start-Process`.
- Keywords hidden by string concatenation or escape characters.
- Any deletion that is not recursive, or that targets a folder below the
  levels listed above.

The red lines are a backstop, not a sandbox. Keep auto-approve off on Windows
until the review understands PowerShell better.
