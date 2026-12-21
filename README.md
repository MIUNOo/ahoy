<p align="center">
  <img src="assets/icon/ahoy-icon-macos-1024.png" alt="Ahoy! app icon" width="128" height="128">
</p>

<h1 align="center">Ahoy!</h1>

<p align="center"><em>Ahoy! Your agent is calling you.</em></p>

<p align="center">
  <a href="https://github.com/MIUNOo/ahoy/actions/workflows/tests.yml"><img src="https://github.com/MIUNOo/ahoy/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <a href="https://github.com/MIUNOo/ahoy/releases/latest"><img src="https://img.shields.io/github/v/release/MIUNOo/ahoy" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--only-blue" alt="License: AGPL-3.0-only"></a>
</p>

<p align="center">English · <a href="README.zh-CN.md">简体中文</a></p>

**Direct your coding agent by phone call.** You are out walking. You call your
computer from your iPhone and say: "The login test is flaky. Find out why and
fix it." Claude Code, at home, starts working in that repository, and you hang
up. Ten minutes later your phone rings. It is your agent: two sentences on what
it found and changed, and it wants to push the branch. You press 1 to approve
and keep walking.

Ahoy is an iPhone app, an app for your computer (a Mac, or a Windows PC, where
it is still experimental) and two small local services that make this work. It
is for developers who already use Claude Code or the Codex CLI and
want to direct the agent the way they would phone a colleague, without a
keyboard or a screen.

- **You phone the agent.** Call your computer and talk, one instruction after
  another, with the phone locked or at your ear. For a single instruction,
  hold a button and speak.
- **The agent phones you.** When a task finishes or needs an approval, your
  iPhone rings like a normal call and the report is read to you. Press 1 to
  approve or 2 to deny; saying "yes" never counts.
- **It runs on your own computer.** Your code and conversations stay on your
  Mac or PC, and there is no account to create. The agent works in project
  folders you allowed, on your machine.
- **It uses the agent you already have.** Ahoy drives the `claude` or `codex`
  command line with your existing login. On iOS 26, speech recognition and
  synthesis run on the phone, so voice costs nothing either.

<p align="center">
  <img src="assets/demo/ahoy-demo.en.gif" alt="Animated demo: you hold a button on the iPhone and ask the agent on your Mac to fix a flaky test, the agent works while the phone is locked, then it phones you with a spoken report and you press 1 to approve the push" width="800">
</p>

<p align="center">
  <img src="assets/screenshots/iphone-approval.en.png" alt="iPhone session page: the agent reports that the tests pass and asks permission to run git push, with Allow, Deny and Always Allow for This Session buttons" width="260">
  &nbsp;&nbsp;
  <img src="assets/screenshots/iphone-callback.en.png" alt="The agent calling back: a banner reading Needs your approval with Later and Answer buttons" width="260">
</p>
<p align="center"><sub>Screens from the app's built-in demo, which runs without a Mac.</sub></p>

<!-- STILL TO COME: the Mac console home and the project picker. -->

> **Status: early.** Ahoy is built by one person and used daily on the author's
> own Mac and iPhone. What is not there yet:
>
> - **The iPhone app is a TestFlight beta**, not yet on the App Store:
>   [join the beta](https://testflight.apple.com/join/JJNJaRwb). It is not offered in mainland China.
> - **The Mac app needs Apple Silicon** and macOS 14.5 or later.
> - **Windows is experimental.** The Windows version has been tested on one PC,
>   and its installer is not code-signed, so SmartScreen warns before it runs.
>   Next to the Mac app it lacks the remote service (the iPhone has to be on
>   the same network, or use Tailscale), automatic updates, voice at the
>   computer and settings for third-party AI providers. Its window lists your
>   sessions and lets you allow, deny or stop them; you start and steer
>   sessions on the iPhone. See [WINDOWS.md](WINDOWS.md).
> - **Free voice needs iOS 26.** Older iPhones, and voice in the Mac app, need
>   an optional cloud speech service (Volcengine, Chinese only); without it
>   they are text only.
> - With a mainland China App Store account the system call screen (CallKit)
>   is not allowed, so calls and callbacks happen inside the app or as
>   notifications.
> - The protocol, settings and file layout will change without notice. The
>   interface and voice are in English and Chinese; code comments and logs are
>   in Chinese.

## Contents

- [Install](#install)
- [What you can do with it](#what-you-can-do-with-it)
- [Using it day to day](#using-it-day-to-day)
- [How it works](#how-it-works)
- [Remote access](#remote-access)
- [AI providers](#ai-providers)
- [Language support](#language-support)
- [Security model](#security-model)
- [Build from source](#build-from-source)
- [Operations](#operations)
- [Troubleshooting](#troubleshooting)
- [Running the tests](#running-the-tests)
- [Repository layout](#repository-layout)
- [Contributing](#contributing)
- [License](#license)
- [Acknowledgements](#acknowledgements)

## Install

Download, pair, talk. The computer side needs no Xcode, no Python and no clone
of this repository.

**You need**

- A computer that is plugged in and set not to sleep: an Apple Silicon Mac
  with macOS 14.5 or later, or a PC with Windows 10 or 11 (x64, experimental).
- Claude Code (`claude`) or the Codex CLI (`codex`) installed on that computer
  and signed in. Ahoy does not include either.
- An iPhone with iOS 17.5 or later; iOS 26 or later for on-device speech
  recognition.

**Steps**

1. **Mac.** Download `Ahoy-<version>.dmg` from the
   [latest release](https://github.com/MIUNOo/ahoy/releases/latest), open it
   and drag **Ahoy** to **Applications**. The app is signed and notarized.
   Open it. macOS reports that Ahoy added background items: these are its
   three services (gateway, task service, remote service), which keep running
   after you close the window so callbacks still arrive. Leave them allowed,
   and allow the microphone and local network when asked.

   **Or Windows (experimental).** Install Claude Code or Codex and sign in
   first; the installer does not include them. Then, from the same
   [latest release](https://github.com/MIUNOo/ahoy/releases/latest), download
   the file named `Ahoy-Setup-…exe` and run it. It is not code-signed, so
   Windows SmartScreen says "Windows protected your PC": choose **More info**,
   then **Run anyway**. Setup needs no administrator rights. Start **Ahoy**
   from the Start Menu; a window opens and an icon appears near the clock.
   When Windows Firewall asks whether Python may accept connections, allow
   it for private networks. [WINDOWS.md](WINDOWS.md#install) has every step.
2. **iPhone.** Install the beta through TestFlight:
   [testflight.apple.com/join/JJNJaRwb](https://testflight.apple.com/join/JJNJaRwb). Open the link on
   the iPhone; it installs Apple's TestFlight app first if you do not have it.
   You can also build the app yourself with Xcode 26:
   [Build the iPhone app](#6-build-the-iphone-app).
3. **Pair.** Follow the **Get Started** card on the Mac console: connect Claude
   or Codex, add the folders the agent may work in, then choose **Show Pairing
   Code** and scan it with the iPhone's Camera app. On Windows, the **Getting
   Started** list in the Ahoy window asks for the same three things: choose a
   project folder, check that Claude Code or Codex is signed in, then press
   **Show Code** and scan it.
4. **Talk.** On the iPhone, tap **New Session**, pick a project, hold **Hold to
   Talk** and say something like "Tell me what this project does." Release to
   send. You see the agent's steps as it works and hear a short summary when
   it finishes. The first time, the phone may need a minute to download the
   speech model.

On the same Wi-Fi this works right away. Away from home, choose **Start Remote
Service** in the console's **…** menu and scan the pairing code again; no VPN is
needed. The Windows version has no remote service yet; away from home it needs
Tailscale. See [Remote access](#remote-access).

<details>
<summary>Updates, where your data is kept, uninstalling</summary>

**Updates.** The app checks once a day, and you can choose **Check for
Updates…** in the Ahoy menu. Nothing is installed without asking.

**Where things are kept**

| Path | Content |
|---|---|
| `~/Library/Application Support/Ahoy/` | Settings (`.env`, including the gateway token), the session database and transcripts, and the remote service's key. Not encrypted. |
| `~/Library/Logs/speech2agent/` | Logs of the app and the three services. |
| Login Keychain, service `speech2agent.provider` | API keys of third-party providers, if you entered any. |

**Uninstall.** Turn Ahoy off in System Settings > General > Login Items, quit
the app, and move it to the Trash. To remove your data as well, delete the two
folders above and the Keychain items.

**On Windows.** There are no automatic updates: download a newer installer and
run it. It replaces the program and keeps your settings, so the iPhone stays
paired. Settings, the session database and logs are in `%LOCALAPPDATA%\Ahoy`
(not encrypted); provider keys, if you stored any, are in the Windows
Credential Manager. **Uninstall Ahoy** in the Start Menu removes the program
and asks whether to delete that folder too. More in
[WINDOWS.md](WINDOWS.md#install).

The licences of the bundled third-party software are in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

</details>

## What you can do with it

**Talk to the agent**

- **Hold to talk**: press, speak, release. On the iPhone and in the Mac app.
- **Stay on a call**: start a system phone call (CallKit) with your computer
  and give one instruction after another. It works on the lock screen, at your
  ear and with headphones.
- **Interrupt**: while the agent works, the talk button becomes **Hold to
  Interrupt**. It stops the task and any speech, and you say something new in
  the same session.
- **Send images** with your next sentence, from the photo library or camera on
  the iPhone, by drag and drop or paste on the Mac. The agent can send images
  back (not yet from a Windows PC).

**Stay in control**

- **Approvals**: before any step that is not on the safe list, the agent stops
  and asks. You answer with on-screen buttons, or with keys 1 (approve) and
  2 (deny) during a call. Spoken words never count as approval.
- **Auto-approve** per session when you trust what it is doing. A short list
  of red-line operations is still refused.
- **Allowed folders**: the agent works only in folders you added at the
  computer. The phone can ask for a new folder, but only a click at the
  computer grants it.

**Get results back**

- **Callbacks**: reports are spoken right away if you are in a call; otherwise
  the iPhone rings and reads the report when you answer.
- **A live transcript** of what the agent reads, runs and changes, with
  Markdown, clickable links and per-file diffs you can open full screen.
- **A session list** with generated titles. A blue dot means an unread report,
  an orange dot means the agent is waiting for you. Swipe to pin or archive;
  archiving a running session asks first and stops its task.

**Choose the model**

- Claude Code with your local login (the default), Codex with your local
  login, or [third-party models](#ai-providers) that speak the Anthropic API.
- Pick the model and reasoning effort per session. You can change them
  mid-session; the change applies from your next sentence.
- A project picker built from your recent Claude Code and Codex projects, git
  repositories in your allowed folders, and favorites. For a folder that is
  not allowed yet, **Request Access on the Mac** shows a prompt on the Mac with
  **Deny**, **Allow Once** and **Add to List**. On Windows that prompt does
  not exist yet: add the folder in the Ahoy window.

## Using it day to day

- **Two ways to talk.** On a session page, **Dispatch by Call** starts a call
  with your computer; after that you just talk. The microphone is gated while
  the agent speaks or works, so its own voice is not taken as a command, and
  the call hangs up by itself after some idle minutes (adjustable in settings).
  **Hold to Talk** is better in noisy places, and it is the only mode on the
  Mac.
- **Keypad during a call.** The system keypad and the on-screen buttons do the
  same thing:

  | Key | Action |
  |---|---|
  | 1 | Approve the pending request |
  | 2 | Deny it. The task stops and waits for a new instruction. |
  | 3 | Hear the progress of this session |
  | 5 | Toggle auto-approve |
  | 0 | Repeat the last report |
  | 1 to 4 | When the agent asks a multiple-choice question, pick an option |

  While a request is waiting, spoken words are not taken as an answer.
- **Callbacks.** How your computer reaches you while Ahoy is in the background
  depends on the build of the iPhone app.
  - **Builds with Apple push** (the TestFlight build, or one you build with a
    paid developer account and [your own
    relay](relay/README.md#self-hosting-if-you-build-the-app-yourself)). When a
    task finishes or needs you, your computer asks a stateless push relay to
    wake the iPhone, and it rings on the system call screen. The relay never
    sees your content. **Callbacks** in the iPhone settings says whether this
    works, lets you choose Ring, Notify or Off, and sends a test notification.
    Push needs current services on the computer; if they are too old, the
    settings say it needs an update.
  - **Self-built apps on a free Apple account** have no push. iOS pauses the
    app in the background, so reports arrive when you open it. **On duty** in
    the iPhone settings keeps the app connected in the background so callbacks
    can ring (it costs some battery), and an optional
    [Bark](https://github.com/Finb/Bark) notification can open the report.

  Where the system call screen (CallKit) is not available (mainland China App
  Store accounts), callbacks ring inside the app or arrive as a notification,
  and calls take place inside the app.

## How it works

```mermaid
flowchart LR
  subgraph phone["iPhone"]
    ios["Ahoy app<br/>on-device speech"]
  end
  subgraph mac["Your Mac"]
    macapp["Ahoy app<br/>console + sessions"]
    gw["voice_gateway<br/>WebSocket :8092"]
    ts["task_server<br/>HTTP 127.0.0.1:8091"]
    agent["claude or codex CLI<br/>in an allowed folder"]
    bridge["IrohBridge<br/>(optional)"]
  end
  volc["Volcengine speech<br/>(optional)"]
  bark["Bark push<br/>(optional)"]
  relay["Push relay<br/>(builds with push)"]
  apns["Apple push"]

  ios -- "LAN or Tailscale" --> gw
  ios -. "iroh tunnel" .-> bridge
  bridge --> gw
  macapp -- "ws://127.0.0.1:8092" --> gw
  macapp -- "console endpoints" --> ts
  gw -- "REST + SSE" --> ts
  ts --> agent
  gw -.-> volc
  gw -.-> bark
  gw -.-> relay
  relay -.-> apns
  apns -.-> ios
```

One session is one agent conversation in one project folder. Every new
sentence continues it, so "that file you just changed" means what you expect.
The services run as user LaunchAgents and keep running after you close the Mac
app, so callbacks still arrive.

On Windows the picture is the same without IrohBridge. The Ahoy window and its
tray icon take the place of the Mac app: they start the two services and keep
them running after you close the window, until you choose **Quit Ahoy**.

<details>
<summary>The components</summary>

- **The apps** (`apps/Speech2Agent`) are one SwiftUI codebase for iOS and macOS.
  The iPhone app is the remote: sessions, transcript, approvals, calls. The Mac
  app shows the same sessions and is also the control console: it starts and
  stops the gateway, shows the pairing code, and manages AI providers, allowed
  folders and remote access.
- **The Windows launcher** (`windows/launcher`) is a small Python program with
  a window and a tray icon. It starts and stops the two services, manages the
  allowed folders, shows the pairing code, and lists sessions so that you can
  allow, deny or stop them at the PC. It has no voice.
- **The voice gateway** (`voice_gateway`) is the only thing the phone talks to.
  It checks the token, binds each connection to a session, turns speech into
  instructions and keypad presses into decisions, decides who may speak when,
  and dispatches callbacks.
- **The task server** (`task_server`) listens on localhost only. It stores
  sessions, transcripts and diffs in SQLite, starts the agent through the Claude
  Agent SDK or `codex app-server`, enforces the folder and tool policy, and
  turns each permission request into a button on your phone.
- **The push relay** (`relay`) lets the gateway wake an iPhone through Apple push
  in builds that include push. It is stateless, holds the APNs key, and only
  ever sees an opaque handle and the kind of notice, never your content. See
  [`relay/README.md`](relay/README.md).

</details>

Where speech runs:

| | Recognition | Synthesis |
|---|---|---|
| iPhone, iOS 26 or later | On the phone (Apple SpeechAnalyzer). Only text goes to the computer. | On the phone (system voices, free and offline). Optionally Volcengine, called directly from the phone with your own key. |
| iPhone, iOS 17.5 to 25 | Volcengine, through the gateway on the computer. The phone streams audio. | On the phone, as above. |
| Mac app | Volcengine, through the gateway. | Volcengine, through the gateway. |

Volcengine (Doubao) is an optional, paid cloud speech service. Without its
credentials everything marked "through the gateway" is text only: transcripts,
approvals and reports still appear on screen, and the app says once that cloud
speech is not set up. If on-device recognition is unavailable or fails, the app
falls back to Volcengine and says why in its settings. In the downloaded app it
is set up under **…** > **Cloud Voice…**.

## Remote access

The phone needs a network path to the gateway on the computer (port 8092). On
a Mac there are three, and the pairing code carries what each one needs.

| Path | What you need | Notes |
|---|---|---|
| Same Wi-Fi | Nothing with the downloaded app. From source: `WS_HOST=0.0.0.0` in `.env`. | The pairing code uses the Mac's `.local` name or its LAN address. Traffic is plain `ws://`. |
| iroh | **Start Remote Service** in the console's **…** menu. From source: `./scripts/install-launchagents.sh iroh`, with `WS_AUTH_TOKEN` set. | Encrypted, no account or VPN. Show the pairing code again and rescan. The phone tries a direct connection first and falls back to iroh. From source, the script builds `apps/IrohBridge` with Xcode's toolchain (the first build downloads the iroh library) and runs it as `com.speech2agent.irohbridge`. |
| Tailscale | Tailscale's Mac app in `/Applications` with MagicDNS on, and the iPhone in the same tailnet | The pairing code uses the Mac's MagicDNS name (`your-mac.tailnet-name.ts.net`). Raw Tailscale IP addresses do not work: iOS App Transport Security blocks them. |

About iroh relays: by default the bridge uses the public relays run by n0, the
company behind iroh. They are outside mainland China, so from there expect
roughly 400 to 600 ms of added latency. You can run your own relay and set it
in the console (**…** > **Remote Connection** > **Relay address…**) or in
`IROH_RELAY_URL`. Rescan the pairing code after changing it.

**On Windows** there are two paths. The same Wi-Fi works once Windows Firewall
allows port 8092 on private networks. There is no iroh service yet, so away
from home you need Tailscale, and because the code in the Ahoy window always
carries the PC's LAN address, you make a code with the PC's MagicDNS name from
the command line. [WINDOWS.md](WINDOWS.md#away-from-home-tailscale) shows how;
this path has not been tested on a real machine.

## AI providers

A session runs on one provider, chosen when you create it.

| Provider | How it runs | Sign-in |
|---|---|---|
| Claude (default) | Claude Code through the Claude Agent SDK | Your local `claude` login. **Connect** in the console runs `claude auth login`. |
| DeepSeek, Kimi, Zhipu GLM, Qwen (Alibaba Cloud Model Studio, Beijing region), MiniMax, OpenRouter | Claude Code pointed at the provider's Anthropic-compatible endpoint | That provider's API key |
| Custom | Claude Code pointed at any Anthropic-compatible URL you enter | That endpoint's key |
| Codex | `codex app-server` | Your local `codex login` (**Connect** runs it), or an optional OpenAI API key |

Keys are entered in the Mac console (**…** > **AI Providers…**), stored in your
login Keychain, and never sent to the phone. The Windows window has no page for
this yet; there, keys go into the Windows Credential Manager from the command
line ([WINDOWS.md](WINDOWS.md#run-from-source), step 3). Approvals, diffs and
images work the same on every provider, except that sessions on providers whose
default model cannot see images do not accept images.

The model list per provider comes from the provider's API where one exists,
with a built-in list as fallback, and you can always type a model name.
Reasoning effort is offered only where the provider documents support for it.

<details>
<summary>Adding a provider</summary>

Any service with an Anthropic-compatible endpoint works through **Custom**
without code changes. To add it as a named preset, add a `Preset` to `PRESETS`
in `task_server/src/task_server/providers.py` (base URL, default model, small
model, whether it accepts images, where to get a key). If it has a model-list
endpoint or effort levels, add it to `task_server/src/task_server/models.py`.
Add tests next to the existing ones in `task_server/tests/test_providers.py`
and `test_models.py`. The Mac console reads the provider list from the task
server, so the app needs no change.

</details>

## Language support

The app follows the system language: Chinese on Chinese systems, English on
everything else. The **Language** setting can override it; the voice switches
right away, the interface text on the next launch. In English, the gateway
speaks English, understands English commands, and the agent is asked to report
in English. The Ahoy window on Windows follows the Windows display language.

English voice needs on-device recognition and synthesis on the iPhone, because
the Volcengine path is set up for Chinese only. If an English connection is not
using on-device speech, the gateway still works but shows a warning. The Mac
app's voice always goes through Volcengine, so use the iPhone for English voice.

A few things stay in Chinese: logs, code comments, the provider error messages
in the Mac console's AI Providers page, the retired SIP path, and some notes the
agent sees internally.

## Security model

Ahoy gives a phone the ability to make an agent run commands and change files
on your computer. It is designed for your own devices on networks you trust.
Read this section before you expose it to anything else.

The paths below (`.env`, `data/`) are relative to the repository when you run
from source. With the downloaded app the same files are in
`~/Library/Application Support/Ahoy/` on a Mac and in `%LOCALAPPDATA%\Ahoy` on
Windows.

**Who can connect.** Every connection to the gateway must present
`WS_AUTH_TOKEN`. The gateway refuses to start on a non-loopback address without
one. The token is in your pairing code; anyone with the code can drive your
agent. To revoke a paired device, change the token in `.env`, restart the
gateway, and pair again.

**Transport.** The app talks to the gateway over plain `ws://`. On a LAN, the
token and everything you say are readable by others on that network. iroh
(QUIC with TLS) and Tailscale (WireGuard) encrypt the connection. Prefer them
on any network you do not fully control.

**What the phone can do:** create sessions in allowed folders, give
instructions, approve or deny requests, toggle auto-approve, read transcripts,
diffs and images, change the model, and ask for access to a folder.

**What the phone cannot do:** add or remove allowed folders, approve its own
access requests, see or change provider keys, or change provider settings.
Those endpoints on the task server only answer requests from the computer
itself that carry a console token stored in `data/console_token`, and no gateway
message is forwarded to them.

**Allowed folders.** A session's folder must be inside an allowed folder,
resolved to its real path, so `..` and symlinks do not escape. The task server
checks it before every turn, so removing a folder takes effect on the next turn
of existing sessions. **Allow Once** grants one new session access to one
folder; the request expires after a few minutes if unused. Within a session, a
hook that runs before every tool call refuses file reads and writes (Read,
Write, Edit, MultiEdit, NotebookEdit) and shell working directories outside the
allowed folders. Known limits:

- Shell command arguments are not checked. A few read-only commands are
  approved automatically (`cat`, `ls`, `git status`, `git diff`, `git log` and
  similar), and the search tools (Glob, Grep) also run without asking, so the
  agent can read files outside the allowed folders if it uses absolute paths.
  Treat the agent as able to read anything your user account can read.
- If the Ahoy repository itself is inside an allowed folder, the agent can read
  your `.env` and `data/` without asking. Keep the clone elsewhere.

**Approvals.** Tools fall into three tiers. Reading and searching, editing files
in the allowed folders, read-only git and running tests are allowed without
asking. Everything else (any other shell command, web fetches, git push,
deleting files) asks you each time. Red-line operations (disk-level commands,
shutdown and reboot, publishing packages) are refused even with auto-approve
on. With Codex, every command and every patch asks for approval, and an
approved command runs outside Codex's sandbox. Approval is per call: you approve
the specific command shown, not a category. Denying stops the task.

**Keys and secrets.**

- Third-party provider keys live only in your login Keychain, readable by
  `/usr/bin/security` (on Windows, in the Credential Manager). The task server
  passes them to the agent process through environment variables. They are not
  written to `.env`, the database, logs or command lines, and never reach the
  phone. When a third-party provider is used, `ANTHROPIC_API_KEY` is cleared so
  a real Anthropic key in your environment is not sent to that provider.
- `.env` holds the gateway token and your Volcengine credentials in plain text.
  Keep it at mode 600.
- `data/` holds the SQLite database with all transcripts, the console token,
  usage records and cached images. It is not encrypted.
- Changes to sensitive files (`.env`, private keys, names containing `secret`,
  `Local.xcconfig` and similar) are shown as line counts only and their content
  is not stored. This does not stop the agent from quoting such a file in its
  reply, or a shell command from printing it.

**What leaves your computer.** Your instructions and the files the agent reads
go to the model provider of the session. With Volcengine, your audio or text
goes to Volcengine. With Bark, the first part of each report goes through the
Bark server you configured. With push, the gateway sends the push relay only an
opaque handle, the kind of notice (call, task done, waiting, missed, test) and
an opaque reference, never task text, reports or session names; the relay
passes a fixed notification to Apple. Your iPhone sends its Apple push token to
the relay, which keeps nothing. The relay's [privacy
statement](relay/README.md#privacy-statement) has the details, and you can run
your own.

**Trust in local software.** Any program running as your user can read
`.env` and `data/console_token` and could drive the agent or approve folder
requests. Ahoy does not defend against software already running as you.

**On Windows.** The two boundaries are the same; their tables are Windows
ones. The folder list refuses drive roots, your profile folder, `AppData`,
Windows, Program Files and other system locations, and the folder Ahoy is
installed in; wide folders such as Documents need a second confirmation.
Command review also knows PowerShell and cmd: disk tools, shutdown, registry
deletion and recursive deletion of broad locations are refused, and a command
it does not clearly understand asks you instead of running. You can also
allow, deny or stop a request in the Ahoy window, which answers through the
console token and is closed to web pages and to other devices. The review is
a backstop, not a sandbox: keep auto-approve off on Windows for now.
[WINDOWS.md](WINDOWS.md#safety-rules-on-windows) has the full rules.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Build from source

You need this section to build the iPhone app (until there is a public build),
or to run and change the Mac side from a clone instead of the download. For
Windows, see [Run from source](WINDOWS.md#run-from-source) in WINDOWS.md.

### Requirements

| What | Notes |
|---|---|
| A Mac that stays on | Runs the gateway, the task server and the agent. macOS 14.5 or later for the Mac app. Developed and tested on Apple Silicon. Plugged in and set not to sleep, or the phone loses it. |
| Xcode 26 or later | Builds both apps. The code uses the iOS 26 and macOS 26 SDKs. |
| Python 3.11 or later | One virtual environment in the repository for both services. Not needed if you only build the iPhone app. |
| An agent | Claude Code (`claude`) signed in with your account, or the Codex CLI (`codex`) signed in. To use a third-party model you still need Claude Code installed, plus that provider's API key. |
| iPhone with iOS 17.5 or later | iOS 26 or later for on-device recognition. On older iOS, voice input needs Volcengine. |
| An Apple ID | You build and sign the iPhone app with your own Apple team. A free Apple ID works, but apps signed with a free account expire after 7 days and must be run from Xcode again. |
| [XcodeGen](https://github.com/yonaskolb/XcodeGen) | Only if you change `project.yml`. The generated Xcode project is committed. `brew install xcodegen`. |

### Quick start

From a clone to your first spoken exchange, with the iPhone on the same Wi-Fi
as your Mac. If you installed the downloaded Mac app and only need the iPhone
app, do steps 1 and 6, then return to [Install](#install).

#### 1. Clone

Clone the repository to a place **outside** the folders you will let the agent
work in. The repository holds your `.env` and the `data/` directory, and an
agent working in a parent folder could read them (see
[Security model](#security-model)).

```bash
git clone https://github.com/MIUNOo/ahoy.git ~/ahoy
cd ~/ahoy
```

The Mac app built from source looks for the repository at
`~/Projects/speech2agent` by default. If you clone somewhere else, you will set
the path in the app in step 5.

#### 2. Python environment

```bash
python3 -m venv .venv          # use Python 3.11 or later, e.g. python3.12 -m venv .venv
.venv/bin/pip install -e 'voice_gateway[dev]' -e 'task_server[dev]' onnxruntime
```

The LaunchAgents run `.venv/bin/python` from the repository, so keep the
environment at `.venv`.

This also pulls in PyTorch (a few GB) as a dependency of `silero-vad`, although
the gateway only uses the ONNX model file inside that package. To skip PyTorch,
install `silero-vad` without its dependencies and the rest explicitly, the way
[the CI workflow](.github/workflows/tests.yml) does.

#### 3. Configure `.env`

```bash
cp .env.example .env
chmod 600 .env
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'   # prints a token for WS_AUTH_TOKEN
```

Open `.env` and set at least these keys. Every key in `.env.example` has a
comment (in Chinese).

| Key | Set it to |
|---|---|
| `WS_HOST` | `0.0.0.0`, so the phone can reach the gateway. The example file binds to `127.0.0.1`, which only the Mac app can use. |
| `WS_AUTH_TOKEN` | The token you just generated. The gateway refuses to start on a non-loopback address without one. It goes into the pairing code; treat it like a password. |
| `ALLOWED_DIRS` | Folders the agent may work in, separated by `;`, for example `/Users/yourname/Projects`. You can also leave it empty and add folders in the Mac app later; until there is at least one, no session can start. |

<details>
<summary>Optional keys</summary>

| Key | Meaning |
|---|---|
| `VOLC_APP_ID`, `VOLC_ACCESS_TOKEN` | Your Volcengine app ID and access token, for cloud speech (Chinese) on the Mac. The account needs Doubao streaming speech recognition 2.0 and Doubao speech synthesis 2.0 enabled, and Volcengine bills for them. Leave both empty if you do not use Volcengine: the gateway starts normally, and an iPhone with on-device recognition and speech does not need them. Without them, the Mac app and iPhones older than iOS 26 get text only. Setting only one counts as not set; the gateway log names the missing one. Do not use a placeholder value, or the gateway will try to reach Volcengine with it. |
| `VOLC_TTS_VOICE_TYPE` | Volcengine voice. Must be a 2.0 voice; the default is `zh_female_xiaohe_uranus_bigtts`. |
| `ASR_DAILY_SECONDS_CAP`, `TTS_DAILY_CHARS_CAP` | Daily Volcengine limits for the gateway. Defaults: 3600 seconds of recognition and 20000 characters of synthesis. `0` means no limit. |
| `BARK_URL`, `BARK_KEY` | [Bark](https://github.com/Finb/Bark) server (`https://api.day.app` for the official one) and your device key, for callback notifications in builds without push. Once a phone has registered for push, the gateway stops sending Bark notifications. |
| `IROH_RELAY_URL` | Your own iroh relay. Empty means the public relays run by n0. |
| `TASK_MODEL` | Pins the model for the local Claude login (default `opus`), so sessions do not drift with your terminal defaults. |
| `CLAUDE_BIN`, `CODEX_BIN` | Leave unset. The task server finds `claude` and `codex` in the usual install locations. Set an absolute path only to pin one. |
| `LOG_CONVERSATION` | `true` writes conversation text to the logs while debugging. See [Logs](#logs). |

The keys starting with `ARI_`, `SIP_` and `AUDIOSOCKET_`, plus
`ALLOWED_CALLER_IDS` and `VOICE_PIN`, belong to the retired SIP entry point.
`VOLC_ASR_WS_URL`, `VOLC_TTS_WS_URL`, `VOLC_ASR_CLUSTER` and `VOLC_TTS_CLUSTER`
are not read by the current code.

</details>

#### 4. Start the services

```bash
./scripts/install-launchagents.sh ws taskserver
```

This installs two user LaunchAgents, `com.speech2agent.wsgateway` (port 8092)
and `com.speech2agent.taskserver` (port 8091), starts them, and waits until both
answer. They start at login and restart if they crash. Running the script
without arguments installs the same two.

For a Mac that should keep serving after a reboot, two system settings matter
(this applies to the downloaded app too):

- Do not sleep on power: `sudo pmset -c sleep 0 disksleep 0`, then check with
  `pmset -g custom`.
- Log in automatically (LaunchAgents start only after login). With FileVault
  on, automatic login is not available; use `sudo fdesetup authrestart` for
  planned restarts.

#### 5. Build and run the Mac app

```bash
open apps/Speech2Agent/Speech2Agent.xcodeproj
```

In Xcode, pick the `Speech2Agent` scheme and "My Mac", then Run. The app is
called Ahoy and is signed ad hoc, so no Apple team is needed. You can copy
`Ahoy.app` from Xcode's Products folder to `/Applications` so you do not need
Xcode to start it. A build you make yourself never checks for updates.

On first launch:

1. If you cloned somewhere other than `~/Projects/speech2agent`, open the app's
   settings and set **Repo path** to your clone. The console uses it to find
   `scripts/gatewayctl.sh` and `.env`.
2. On the console (the home page of the main window), turn the **Gateway**
   switch on and wait for it to show running.
3. Open **…** > **AI Providers…**. If the Claude row says you are not signed in,
   click **Connect** and finish the login in the browser that opens. Use the
   Codex row the same way if you prefer Codex.
4. Open **Allowed Folders…** and add the folder that holds your projects, unless
   you already set `ALLOWED_DIRS`. The root, your home folder itself, system
   folders and credential folders are refused.

#### 6. Build the iPhone app

1. Find your Team ID in Xcode > Settings > Accounts (a 10-character code such as
   `ABCDE12345`), and put it in a local, untracked config file:

   ```bash
   cd apps/Speech2Agent/Configs
   cp Local.xcconfig.example Local.xcconfig
   # edit Local.xcconfig: DEVELOPMENT_TEAM = ABCDE12345
   ```

   Do not pick the team in Xcode's Signing panel; that writes it into the
   project file. Never commit `Local.xcconfig`.

2. Set your own iPhone bundle identifier. Bundle identifiers are unique across
   Apple teams, and the default one is registered to the maintainer. Add a
   second line to the same `Local.xcconfig`:

   ```
   AHOY_IOS_BUNDLE_ID = com.yourname.ahoy.ios
   ```

3. On the iPhone, turn on Developer Mode (Settings > Privacy & Security), and
   connect it to the Mac.
4. Open `apps/Speech2Agent/Speech2Agent.xcodeproj`, pick the `Speech2Agent-iOS`
   scheme and your iPhone, then Run. With a free account, trust your developer
   certificate on the phone the first time (Settings > General > VPN & Device
   Management).

A free account cannot use Apple push, so this build has no push; see
**Callbacks** under [Using it day to day](#using-it-day-to-day). With a paid
developer account you can build with push and your own relay, as described in
[`relay/README.md`](relay/README.md#self-hosting-if-you-build-the-app-yourself).

#### 7. Pair the phone

On the Mac, click **Show Pairing Code** on the console or in the Ahoy menu bar
item. Scan it with the iPhone's **Camera** app, open the link in Ahoy, and
confirm. Allow local network access when iOS asks. The phone remembers the Mac
from now on and reconnects by itself.

The code contains your gateway token, so do not share screenshots of it. It
hides itself after two minutes or when the window loses focus.

#### 8. Say something

As in step 4 of [Install](#install): tap **New Session**, pick a project, hold
**Hold to Talk** and speak. If you do not hear anything, check
[Troubleshooting](#troubleshooting).

## Operations

Mostly for source installs on a Mac. The downloaded app starts, stops and
restarts its services from the console, and offers **Advanced Settings…** in
the **…** menu if a port is taken. On Windows the Ahoy window does this; see
[WINDOWS.md](WINDOWS.md).

<details>
<summary><code>scripts/gatewayctl.sh</code>: start, stop and restart the services</summary>

```bash
scripts/gatewayctl.sh [--dry-run] [start|stop|restart|status] [sip|ws|task|iroh|all]

scripts/gatewayctl.sh status ws        # is the gateway running?
scripts/gatewayctl.sh restart ws       # after changing gateway code or .env
scripts/gatewayctl.sh restart task     # after changing task server code (interrupts running tasks)
scripts/gatewayctl.sh --dry-run stop ws  # print what would run, change nothing
```

- `ws` is `com.speech2agent.wsgateway` (port 8092), `task` is
  `com.speech2agent.taskserver` (port 8091), `iroh` is the remote bridge, and
  `sip` is the retired SIP gateway. **Without a service name the script acts on
  `sip`**, for backward compatibility. `all` means `sip` and `ws`, not `task`.
- `stop` keeps a service off across reboots (`launchctl disable` plus
  `bootout`); only `start` turns it back on. `restart` refuses to start a
  stopped service. The console's gateway switch calls `start` and `stop ws`,
  and the **…** menu has **Restart Gateway** and **Restart Task Service**.
- Running services do not pick up new code by themselves. After pulling,
  restart whichever component changed.
- To remove the LaunchAgents: `./scripts/install-launchagents.sh --uninstall`
  (without service names it removes everything it may have installed, including
  `iroh` and the SIP ones; you can also name a few). `--dry-run` only prints
  which services it would install or remove.

</details>

### Logs

All in `~/Library/Logs/speech2agent/` (on Windows, `%LOCALAPPDATA%\Ahoy\logs`).
Conversation content is not logged by
default: what you said, what is read aloud, instructions sent to the agent and
session titles appear only as a length (`<hidden, 42 chars>`), and the app log
reduces project folders and the gateway address to a rough form. To see the
text while debugging, set `LOG_CONVERSATION=true` in `.env` and restart the
gateway and the task server; the app logs the text only in a Debug build. Turn
it off again afterwards.

<details>
<summary>The log files</summary>

| File | Content |
|---|---|
| `com.speech2agent.wsgateway.log` | The gateway. Times are UTC, time of day only, with ANSI color codes. The file is not rotated (it keeps growing; stop the gateway and delete it if it gets too big). |
| `com.speech2agent.taskserver.log` | The task server, same format. |
| `app.log` | The Mac app, in local time. Past 5 MB it starts a new file and keeps the previous one as `app.log.1`. The iPhone app writes its own `app.log` inside its container; get it with Xcode (Devices and Simulators, Download Container). |

The service names above are those of a source install. The downloaded app's
services write `com.speech2agent.app.wsgateway.log` and
`com.speech2agent.app.taskserver.log` in the same folder.

</details>

### Spending

Only Volcengine costs money, and only if you set it up. The console's **Service
Status** shows today's estimated Volcengine spend for the gateway. It turns red
at 80% of a cap, and paid calls stop at the cap until the next day.

<details>
<summary>Caps, usage records and silence gating</summary>

Change the caps in `.env` (`ASR_DAILY_SECONDS_CAP`, `TTS_DAILY_CHARS_CAP`) and
restart the gateway. The usage records are in `data/usage/`; the amounts are
estimates from unit prices, and your Volcengine bill is the real number. The
iPhone's direct Volcengine synthesis has its own daily character limit in the
app's settings.

In a call that uses Volcengine recognition, the phone streams audio to the Mac
for free, and the gateway opens a paid recognition request only while a voice
activity detector hears speech. A silent call costs nothing.

</details>

## Troubleshooting

| Symptom | What to check |
|---|---|
| The phone cannot connect | The card on the phone says why. "Gateway is off": turn on the switch in the console. Pairing no longer valid: the token changed, scan again. With Tailscale, the address must be the MagicDNS name (`*.ts.net`); a raw Tailscale IP is blocked by iOS without any trace in the gateway log. |
| No session can start | There is no allowed folder yet. Add one in the console under **Allowed Folders…** (on Windows: **Settings** > **Allowed Folders** > **Add** in the Ahoy window). |
| The agent says it is not signed in | Open **…** > **AI Providers…** and click **Connect** on the Claude or Codex row. On Windows, the **Agent** section of the Ahoy window shows the sign-in command; run it, then press **Check Again**. |
| macOS says "codex-code-mode-host" (or "codex") cannot be verified | That file is part of OpenAI's Codex CLI, not Ahoy; macOS sometimes blocks it on first launch. Do not move it to the Trash. With a Homebrew install, run `xattr -d com.apple.quarantine "$(brew --prefix)"/Caskroom/codex/*/bin/*` in Terminal (a "No such xattr" line is harmless), or reinstall Codex, then try again. |
| The phone cannot reach a Windows PC | Windows Firewall has to allow port 8092 on private networks, and Windows must treat your Wi-Fi as a private network. **iPhone cannot connect?** next to the pairing code has the command; see [WINDOWS.md](WINDOWS.md#install), step 4. |
| Windows says "Windows protected your PC" | The installer is not code-signed. Choose **More info**, then **Run anyway**. |
| No sound, text only | The banner says why. Usually cloud speech is not set up and the connection is not using on-device speech: on the iPhone, set Recognition and Speech to On This Phone (recognition needs iOS 26), or set up Volcengine. |
| The iPhone app no longer opens after a week | A free-account signature expired. Run it from Xcode again. |
| Xcode cannot register the bundle identifier | Set `AHOY_IOS_BUNDLE_ID` to your own value in `Local.xcconfig` ([step 6](#6-build-the-iphone-app)). |

<details>
<summary>More: gateway start-up, Volcengine errors, lost audio, freezes</summary>

| Symptom | What to check |
|---|---|
| The gateway does not start | Look at the end of `com.speech2agent.wsgateway.log`, and run `scripts/gatewayctl.sh status ws`. Common causes: `WS_AUTH_TOKEN` empty with `WS_HOST=0.0.0.0`; another process on port 8092. Empty Volcengine keys do not stop it; the log only notes that cloud speech is off. |
| No sound with Volcengine set up | `VOLC_APP_ID` and `VOLC_ACCESS_TOKEN` must both be set; after changing `.env`, run `scripts/gatewayctl.sh restart ws`. Quota used up: check the 2.0 quota in the Volcengine console (log code `45000292 quota exceeded`). `55000000 resource ID is mismatched`: the voice and resource are from different generations; use a 2.0 voice. Daily cap reached: see [Spending](#spending). |
| Your voice is not picked up | Turn on Settings › Diagnostics: the session page then shows a small line with how many seconds of audio were sent and the current level. If the seconds do not grow, capture did not start; if the level stays near -90 dB or says "silent", only silence is sent. In the gateway log, search for `上行开始全 0` and `持续通话上行体检`. If it stays broken, hang up and use Hold to Talk. |
| The first sentence after entering a session is lost | In the gateway log, look at that sentence's request open time and whether the audio was re-sent. A slow network to Volcengine (TLS handshakes of several seconds) is a known cause. |
| The app freezes | Search `app.log` for `主线程卡住了`; the line names the last thing the main thread was doing. If iOS killed the app, there is a `0x8BADF00D` crash report on the device. |
| Task server behaves like old code | It is still the old process. The console says so; run `scripts/gatewayctl.sh restart task`. |

</details>

## Running the tests

Python (each component separately, from its own directory):

```bash
(cd voice_gateway && ../.venv/bin/python -m pytest -q)
(cd task_server && ../.venv/bin/python -m pytest -q)
```

Swift unit tests (macOS; all unit tests hang off the `Speech2Agent` scheme):

```bash
DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer \
  xcodebuild test -project apps/Speech2Agent/Speech2Agent.xcodeproj \
  -scheme Speech2Agent -destination 'platform=macOS'
```

Build the iPhone app for the simulator, without signing:

```bash
xcodebuild build -project apps/Speech2Agent/Speech2Agent.xcodeproj \
  -scheme Speech2Agent-iOS -destination 'generic/platform=iOS Simulator'
```

The simulator has no usable microphone and no CallKit call screen, so calls,
callbacks and audio routing can only be checked on a real iPhone.
[`apps/Speech2Agent/README.md`](apps/Speech2Agent/README.md) (in Chinese)
describes the debug launch arguments that drive the app without a microphone.

CI runs the Python suites, the push relay's tests and the Swift tests on every
push and pull request
([`.github/workflows/tests.yml`](.github/workflows/tests.yml)). The Python
suites and the Windows launcher's tests also run on a Windows runner
([`.github/workflows/windows.yml`](.github/workflows/windows.yml)); to run them
yourself on Windows, see [WINDOWS.md](WINDOWS.md#run-the-tests).

## Repository layout

| Path | What it is |
|---|---|
| `apps/Speech2Agent/` | The iPhone and Mac apps (Xcode project and scheme `Speech2Agent`; the product is `Ahoy.app`). `project.yml` is the source of truth for the Xcode project. |
| `apps/IrohBridge/` | The optional iroh remote bridge (Swift package). |
| `apps/AhoyServices/` | The launcher that runs the bundled services inside the downloaded `Ahoy.app`. |
| `voice_gateway/` | The WebSocket gateway (Python package `voice_gateway`). |
| `task_server/` | The task server (Python package `task_server`). |
| `relay/` | The stateless push relay. |
| `windows/` | The Windows version (experimental): the launcher with its window and tray icon (`windows/launcher`), the Inno Setup script, and the scripts that build and smoke-test the installer. See [WINDOWS.md](WINDOWS.md). |
| `scripts/` | Install, release and operations scripts. |
| `assets/icon/` | The app icon sources and the script that renders them. |
| `asterisk/`, `skill/`, and the SIP-related scripts | The retired SIP phone entry point. |

Internal names such as `speech2agent://`, `com.speech2agent.*`, the Keychain
service `speech2agent.provider` and the log folder keep the project's original
name. They are identifiers, not branding, and changing them would break
existing installs.

<details>
<summary>The retired SIP entry point</summary>

Ahoy started as a softphone setup: a SIP app on the phone, Asterisk on the Mac,
and the gateway's AudioSocket server. It was replaced by the native app because
an audio channel cannot carry structured data, iOS does not receive SIP calls
in the background, and AudioSocket does not forward keypad tones. The code,
the `asterisk/etc/` templates and the scripts (`install-asterisk.sh`,
`deploy-asterisk-config.sh`, `verify-asterisk.sh`, `check-dtmf-path.sh`,
`phone.sh`, `bootstrap-env.sh`) are still in the repository but are not
maintained. `scripts/install-launchagents.sh asterisk gateway` and
`scripts/phone.sh on` start the SIP gateway again.

</details>

## Contributing

Issues and pull requests are welcome. External contributors need to sign the
[Contributor License Agreement](CLA.md) once; the CLA bot explains how on your
first pull request. You keep the copyright, and the maintainer may also release
your contribution under other terms, including commercial ones. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the details and the
[Code of Conduct](CODE_OF_CONDUCT.md).

## License

Copyright © 2026 MIUNOo

Ahoy is licensed under the [GNU Affero General Public License v3.0 only](LICENSE)
(AGPL-3.0-only). You may use, modify and share it. If you distribute a modified
version, or let others use a modified version over a network, you must make the
complete corresponding source available under the same license. The maintainer
also offers the project under commercial licenses. Third-party software that
ships inside the apps is listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Claude Code and Codex are
not included in the Mac app or the Windows installer: you install them
yourself, under their makers' terms.

Claude is a trademark of Anthropic PBC, and Codex is a trademark of OpenAI.
Ahoy is an independent project and is not affiliated with or endorsed by them.
See [NOTICE](NOTICE).

## Acknowledgements

These projects informed the design:

- [theNetworkChuck/claude-phone](https://github.com/theNetworkChuck/claude-phone): splitting the media layer from the agent layer.
- [hkjarral/AVA-AI-Voice-Agent-for-Asterisk](https://github.com/hkjarral/AVA-AI-Voice-Agent-for-Asterisk): connecting AI to Asterisk through AudioSocket.
- [huggingface/speech-to-speech](https://github.com/huggingface/speech-to-speech): the queue and thread model of a speech pipeline.
- [livekit-examples/outbound-caller-python](https://github.com/livekit-examples/outbound-caller-python): orchestrating outbound calls.
- [pipecat-ai/pipecat](https://github.com/pipecat-ai/pipecat): priority frames for barge-in.

Ahoy is built on [iroh](https://github.com/n0-computer/iroh) for remote
connections, [Silero VAD](https://github.com/snakers4/silero-vad) for voice
activity detection, the [Claude Agent SDK](https://github.com/anthropics/claude-agent-sdk-python),
[Sparkle](https://sparkle-project.org) for updates,
[XcodeGen](https://github.com/yonaskolb/XcodeGen),
[python-build-standalone](https://github.com/astral-sh/python-build-standalone)
for the bundled Python, and [Inno Setup](https://jrsoftware.org/isinfo.php) for
the Windows installer.
