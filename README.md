<p align="center">
  <img src="assets/icon/ahoy-icon-macos-1024.png" alt="Ahoy! app icon" width="128" height="128">
</p>

<h1 align="center">Ahoy!</h1>

<p align="center"><em>Ahoy! Your agent is calling you.</em></p>

<p align="center">
  <a href="https://github.com/MIUNOo/ahoy/actions/workflows/tests.yml"><img src="https://github.com/MIUNOo/ahoy/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--only-blue" alt="License: AGPL-3.0-only"></a>
</p>

<p align="center">English · <a href="README.zh-CN.md">简体中文</a></p>

Ahoy lets you talk to a coding agent on your Mac from your iPhone. You hold a
button and say what you want, or start a call and keep talking. Claude Code or
Codex does the work in a project folder on the Mac, asks you before risky steps,
and calls you back with a short spoken report when it is done. It is meant for
developers who want to keep an agent busy while they are away from the keyboard:
walking, cooking, commuting.

Everything runs on your own Mac. There is no hosted service and no account to
create. The Mac app is a [download](#install); the iPhone app you currently
build yourself.

<!--
  SCREENSHOTS / DEMO GIF GO HERE.
  Planned: iPhone session page during a task, an approval request, the Mac console home,
  the project picker, and a short GIF of hold-to-talk followed by the spoken callback.
-->

> **Status.** Ahoy is early software, built by one person for their own use. It
> works day to day on the author's Mac and iPhone, but setup is manual, rough
> edges remain, and the protocol, settings and file layout will change without
> notice. The app text and voice support Chinese and English; the code comments
> and logs are in Chinese.

## Contents

- [What you can do with it](#what-you-can-do-with-it)
- [How it works](#how-it-works)
- [Install](#install)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Using it day to day](#using-it-day-to-day)
- [Remote access](#remote-access)
- [AI providers](#ai-providers)
- [Language support](#language-support)
- [Security model](#security-model)
- [Operations](#operations)
- [Troubleshooting](#troubleshooting)
- [Running the tests](#running-the-tests)
- [Repository layout](#repository-layout)
- [Contributing](#contributing)
- [License](#license)
- [Acknowledgements](#acknowledgements)

## What you can do with it

**Talk to the agent**

- Hold to talk: press, speak, release to send. Works on the iPhone and the Mac.
- Continuous call on the iPhone: start a system phone call (CallKit) with your
  Mac and keep talking. It keeps working on the lock screen, at your ear and
  with headphones. The microphone is gated while the agent speaks or works, so
  its own voice is not taken as a command.
- Hold to interrupt: while the agent works, press and hold to stop it and give
  a new instruction in the same session.
- Send images with your next sentence: from the photo library or camera on the
  iPhone, by drag and drop or paste on the Mac. The agent can send images back.

**Stay in control**

- Approvals: before any step that is not on the safe list, the agent stops and
  asks. You answer with on-screen buttons, or with keys 1 (approve) and 2 (deny)
  during a call. Spoken words never count as approval. Denying stops the task.
- Auto-approve per session when you trust what it is doing. A short list of
  red-line operations is still refused.
- Allowed folders: the agent works only in folders you added on the Mac. The
  phone can ask for a new folder, but only a click on the Mac grants it.

**Get results back**

- Callbacks: when a task finishes or needs you, the report is spoken right away
  if you are in a call. Otherwise the iPhone rings with a CallKit call and reads
  the report when you answer. Official builds ring even while the app is in the
  background, through Apple push and a stateless relay that never sees your
  content. Self-built apps on a free Apple account cannot use push; they ring
  while connected, and an optional [Bark](https://github.com/Finb/Bark)
  notification reaches you otherwise.
- A live transcript of what the agent reads, runs and changes, with Markdown
  rendering, clickable links, and per-file diffs you can open full screen.
- A session list with generated titles, unread and waiting-for-you dots, pin,
  archive and restore.

**Choose the brains**

- Claude Code with your local login (the default), Codex with your local login,
  or third-party models that speak the Anthropic API, run through Claude Code.
  One-click "Connect" for the Claude and Codex logins.
- Pick the model and reasoning effort per session, and change them mid-session.
- A project picker for new sessions, built from your recent Claude Code and
  Codex projects, git repositories in your allowed folders, and favorites.

**Speech where you want it**

- On the iPhone, speech recognition and synthesis run on the device by default
  (recognition needs iOS 26). Nothing is billed.
- Optional cloud speech through Volcengine (Doubao), with a per-day spending cap
  and silence gating so idle calls cost nothing.
- Chinese and English, for both the interface and the voice.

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

- **The apps** (`apps/Speech2Agent`) are one SwiftUI codebase for iOS and macOS.
  The iPhone app is the remote: sessions, transcript, approvals, calls. The Mac
  app shows the same sessions and is also the control console: it starts and
  stops the gateway, shows the pairing code, and manages AI providers, allowed
  folders and remote access.
- **The voice gateway** (`voice_gateway`) is the only thing the phone talks to.
  It checks the token, binds each connection to a session, turns speech into
  instructions and keypad presses into decisions, decides who may speak when,
  and dispatches callbacks.
- **The task server** (`task_server`) listens on localhost only. It stores
  sessions, transcripts and diffs in SQLite, starts the agent through the Claude
  Agent SDK or `codex app-server`, enforces the folder and tool policy, and
  turns each permission request into a button on your phone.
- **One session is one agent conversation** in one project folder. Every new
  sentence continues the same conversation, so "that file you just changed"
  means what you expect.
- Both services run as user LaunchAgents, so they keep running after you close
  the Mac app, and callbacks still arrive.
- **The push relay** (`relay`) lets the gateway wake an iPhone through Apple push
  in builds that include push. It is stateless, holds the APNs key, and only
  ever sees an opaque handle and the kind of notice, never your content. See
  [`relay/README.md`](relay/README.md).

Where speech runs:

| | Recognition | Synthesis |
|---|---|---|
| iPhone, iOS 26 or later | On the phone (Apple SpeechAnalyzer). Only text goes to the Mac. | On the phone (system voices, free and offline). Optionally Volcengine, called directly from the phone with your own key. |
| iPhone, iOS 17.5 to 25 | Volcengine, through the gateway on the Mac. The phone streams audio. | On the phone, as above. |
| Mac app | Volcengine, through the gateway. | Volcengine, through the gateway. |

If on-device recognition is unavailable or fails, the app falls back to
Volcengine and says why in its settings.

Volcengine is optional. Without its credentials the gateway still starts and
works: an iPhone with on-device recognition and on-device speech has full
voice, and everything marked "through the gateway" above is text only.
Transcripts, approvals and reports still appear on screen, and the app says
once, the first time voice is needed, that cloud speech is not set up.

## Install

If you only want to use Ahoy, download the Mac app. You do not need Xcode,
Python or a clone of this repository.

**You need**

- An Apple Silicon Mac with macOS 14.5 or later, plugged in and set not to sleep.
- An agent on that Mac: Claude Code (`claude`) or the Codex CLI (`codex`),
  signed in.
- An iPhone with iOS 17.5 or later and the Ahoy iPhone app. The iPhone app is
  meant to be distributed through TestFlight, but there is no public link yet.
  Until one is posted here, build it yourself: steps 1 and 6 of
  [Quick start](#quick-start).

**Steps**

1. Download `Ahoy-<version>.dmg` from the
   [latest release](https://github.com/MIUNOo/ahoy/releases/latest), open it,
   and drag **Ahoy** to **Applications**. The app is signed and notarized.
2. Open Ahoy from Applications. macOS tells you that Ahoy added background
   items: these are its three services (gateway, task service, remote service),
   which keep running after you close the window so callbacks still arrive.
   Leave them allowed in System Settings > General > Login Items.
   Allow the microphone and local network access when macOS asks.
3. Follow the **Get Started** card on the console: connect Claude or Codex, add
   the folders the agent may work in, then choose **Show Pairing Code** and scan
   it with the iPhone's Camera app.

On the same Wi-Fi this works right away. Away from home, choose **Start Remote
Service** in the **…** menu and scan the pairing code again; Tailscale is not
required. Cloud speech (Volcengine) is optional and is set up under **…** >
**Cloud Voice…**.

**Updates.** Choose **Check for Updates…** in the Ahoy menu. Updates are never
installed without asking.

**Where things are kept**

| Path | Content |
|---|---|
| `~/Library/Application Support/Ahoy/` | Settings (`.env`, including the gateway token), the session database and transcripts, and the remote service's key. Not encrypted. |
| `~/Library/Logs/speech2agent/` | Logs of the app and the three services. |
| Login Keychain, service `speech2agent.provider` | API keys of third-party providers, if you entered any. |

**Uninstall.** Turn Ahoy off in System Settings > General > Login Items, quit the app, and move it to the Trash. To remove your data as
well, delete the two folders above and the Keychain items.

The licences of the bundled third-party software are in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

The rest of this page, from [Requirements](#requirements) to
[Quick start](#quick-start), is about building and running Ahoy from source.

## Requirements

For building from source.

| What | Notes |
|---|---|
| A Mac that stays on | Runs the gateway, the task server and the agent. macOS 14.5 or later for the Mac app. Developed and tested on Apple Silicon. Plugged in and set not to sleep, or the phone loses it. |
| Xcode 26 or later | Builds both apps. The code uses the iOS 26 and macOS 26 SDKs. |
| Python 3.11 or later | One virtual environment in the repository for both services. |
| An agent | Claude Code (`claude`) signed in with your account, or the Codex CLI (`codex`) signed in. To use a third-party model you still need Claude Code installed, plus that provider's API key. |
| iPhone with iOS 17.5 or later | iOS 26 or later for on-device recognition. On older iOS, voice input needs Volcengine. |
| An Apple ID | You build and sign the iPhone app with your own Apple team. A free Apple ID works, but apps signed with a free account expire after 7 days and must be run from Xcode again. There is no public App Store or TestFlight build yet. |
| [XcodeGen](https://github.com/yonaskolb/XcodeGen) | Only if you change `project.yml`; not needed to follow this guide. The generated Xcode project is committed. `brew install xcodegen`. |

Optional:

| What | For |
|---|---|
| [Tailscale](https://tailscale.com) (the Mac app in `/Applications`, and the iPhone app in the same tailnet) | Reaching your Mac from outside your Wi-Fi. |
| The iroh remote service (built from `apps/IrohBridge`) | Reaching your Mac from outside without Tailscale. |
| A Volcengine account with Doubao streaming speech recognition 2.0 and Doubao speech synthesis 2.0 enabled | Chinese cloud speech. Needed for voice in the Mac app and on iPhones older than iOS 26; without it those are text only. Billed by Volcengine. |
| The [Bark](https://github.com/Finb/Bark) iOS app | Notifications for callbacks while the Ahoy app is not running, for builds without push. Once a phone has registered for push, the gateway stops sending Bark notifications. |

## Quick start

This is the build-from-source path; if you installed the download, see
[Install](#install) instead. It takes you from a clone to your first spoken exchange with an iPhone on the
same Wi-Fi as your Mac. Each step says whether it is optional.

### 1. Clone

Clone the repository to a place **outside** the folders you will let the agent
work in. The repository holds your `.env` and the `data/` directory, and an
agent working in a parent folder could read them (see
[Security model](#security-model)).

```bash
git clone https://github.com/MIUNOo/ahoy.git ~/ahoy
cd ~/ahoy
```

The Mac app looks for the repository at `~/Projects/speech2agent` by default.
If you clone somewhere else, you will set the path in the app in step 5.

### 2. Python environment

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

### 3. Configure `.env`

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

Optional keys you may want now or later:

| Key | Meaning |
|---|---|
| `VOLC_APP_ID`, `VOLC_ACCESS_TOKEN` | Your Volcengine app ID and access token, for cloud speech (Chinese) on the Mac. Leave both empty if you do not use Volcengine: the gateway starts normally, and an iPhone with on-device recognition and speech does not need them. Without them, the Mac app and iPhones older than iOS 26 get text only. Setting only one counts as not set; the gateway log names the missing one. Do not use a placeholder value, or the gateway will try to reach Volcengine with it. |
| `VOLC_TTS_VOICE_TYPE` | Volcengine voice. Must be a 2.0 voice; the default is `zh_female_xiaohe_uranus_bigtts`. |
| `ASR_DAILY_SECONDS_CAP`, `TTS_DAILY_CHARS_CAP` | Daily Volcengine limits for the gateway. Defaults: 3600 seconds of recognition and 20000 characters of synthesis. `0` means no limit. |
| `BARK_URL`, `BARK_KEY` | Bark server (`https://api.day.app` for the official one) and your device key. |
| `IROH_RELAY_URL` | Your own iroh relay. Empty means the public relays run by n0. |
| `TASK_MODEL` | Pins the model for the local Claude login (default `opus`), so sessions do not drift with your terminal defaults. |
| `CLAUDE_BIN`, `CODEX_BIN` | Leave unset. The task server finds `claude` and `codex` in the usual install locations. Set an absolute path only to pin one. |

The keys starting with `ARI_`, `SIP_` and `AUDIOSOCKET_`, plus
`ALLOWED_CALLER_IDS` and `VOICE_PIN`, belong to the retired SIP entry point.
`VOLC_ASR_WS_URL`, `VOLC_TTS_WS_URL`, `VOLC_ASR_CLUSTER` and `VOLC_TTS_CLUSTER`
are not read by the current code.

### 4. Start the services

```bash
./scripts/install-launchagents.sh ws taskserver
```

This installs two user LaunchAgents, `com.speech2agent.wsgateway` (port 8092)
and `com.speech2agent.taskserver` (port 8091), starts them, and waits until both
answer. They start at login and restart if they crash. Running the script
without arguments installs the same two; the retired SIP gateway and Asterisk
are installed only when you name them (`asterisk gateway`).

For a Mac that should keep serving after a reboot, two system settings matter:

- Do not sleep on power: `sudo pmset -c sleep 0 disksleep 0`, then check with
  `pmset -g custom`.
- Log in automatically (LaunchAgents start only after login). With FileVault
  on, automatic login is not available; use `sudo fdesetup authrestart` for
  planned restarts.

### 5. Build and run the Mac app

```bash
open apps/Speech2Agent/Speech2Agent.xcodeproj
```

In Xcode, pick the `Speech2Agent` scheme and "My Mac", then Run. The app is
called Ahoy and is signed ad hoc, so no Apple team is needed. You can copy
`Ahoy.app` from Xcode's Products folder to `/Applications` so you do not need
Xcode to start it.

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

### 6. Build the iPhone app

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
4. In Xcode, pick the `Speech2Agent-iOS` scheme and your iPhone, then Run. With a
   free account, trust your developer certificate on the phone the first time
   (Settings > General > VPN & Device Management).

A free account cannot use Apple push, so this build has no push; see
**Callbacks** under [Using it day to day](#using-it-day-to-day). With a paid
developer account you can build with push and your own relay, as described in
[`relay/README.md`](relay/README.md#self-hosting-if-you-build-the-app-yourself).

### 7. Pair the phone

On the Mac, click **Show Pairing Code** on the console or in the Ahoy menu bar
item. Scan it with the iPhone's **Camera** app, open the link in Ahoy, and
confirm. Allow local network access when iOS asks. The phone remembers the Mac
from now on and reconnects by itself.

The code contains your gateway token, so do not share screenshots of it. It
hides itself after two minutes or when the window loses focus.

### 8. Say something

On the iPhone, tap **New Session**, pick a project, and hold **Hold to Talk**
while you say something like "Tell me what this project does." Release to send.
You will see the agent's steps in the transcript, and hear a short summary when
it finishes. The first time, the phone may need a minute to download the
speech model.

If you do not hear anything, check [Troubleshooting](#troubleshooting).

## Using it day to day

- **Two ways to talk.** On a session page, **Dispatch by Call** starts a call
  with your Mac; after that you just talk, one instruction after another. The
  call hangs up by itself after some idle minutes (adjustable in settings).
  **Hold to Talk** is better in noisy places, and it is the only mode on the Mac.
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
- **Interrupt.** While the agent works, the talk button turns into **Hold to
  Interrupt**: pressing it stops the task and any speech, and you can give a
  new instruction in the same session.
- **Callbacks.** How your Mac reaches you while Ahoy is in the background
  depends on the build.
  - **Official App Store / TestFlight builds** register for Apple push. When a
    task finishes or needs you, your Mac asks the push relay to wake the iPhone,
    and it rings on the system call screen. **Callbacks** in the iPhone settings
    says whether this works, lets you choose Ring, Notify or Off, and sends a
    test notification. Push needs current Mac services: an older gateway does not
    offer it, and the settings say the Mac needs an update.
  - **Self-built apps on a free Apple account** have no push. iOS pauses the app
    in the background, so reports arrive when you open it. **On duty** in the
    iPhone settings keeps the app connected in the background so callbacks can
    ring (it costs some battery), and Bark can send a notification that opens
    the report.

  In regions where the system call screen (CallKit) is not available, callbacks
  ring inside the app or arrive as a notification, and calls take place inside
  the app.
- **Session list.** A blue dot means an unread report; an orange dot means the
  agent is waiting for you. Swipe to pin or archive. Archiving a running
  session asks first and stops its task. Archived sessions are at the bottom of
  the list.
- **Models.** The provider is fixed when you create a session. The model and
  effort can be changed from the session page and apply from the next sentence.
- **Projects.** The project picker lists folders you can use and folders you
  have used before that are not allowed yet. For those, **Request Access on the
  Mac** shows a prompt on the Mac with **Deny**, **Allow Once** and **Add to
  List**.

## Remote access

The phone needs a network path to port 8092 on the Mac. There are three, and the
pairing code carries what each one needs.

| Path | What you need | Notes |
|---|---|---|
| Same Wi-Fi | `WS_HOST=0.0.0.0` | The pairing code uses the Mac's `.local` name or its LAN address. Traffic is plain `ws://`. |
| Tailscale | Tailscale's Mac app in `/Applications` with MagicDNS on, and the iPhone in the same tailnet | The pairing code uses the Mac's MagicDNS name (`your-mac.tailnet-name.ts.net`). Raw Tailscale IP addresses do not work: iOS App Transport Security blocks them. |
| iroh | `./scripts/install-launchagents.sh iroh`, and `WS_AUTH_TOKEN` set | Builds `apps/IrohBridge` with Xcode's toolchain (the first build downloads the iroh library) and runs it as `com.speech2agent.irohbridge`. Show the pairing code again and rescan. The phone tries a direct connection first and falls back to iroh. |

About iroh relays: by default the bridge uses the public relays run by n0, the
company behind iroh. They are outside mainland China, so from there expect
roughly 400 to 600 ms of added latency. You can run your own relay and set it
in the console (**…** > **Remote Connection** > **Relay address…**) or in
`IROH_RELAY_URL`. Rescan the pairing code after changing it.

## AI providers

A session runs on one provider, chosen when you create it.

| Provider | How it runs | Sign-in |
|---|---|---|
| Claude (default) | Claude Code through the Claude Agent SDK | Your local `claude` login. **Connect** in the console runs `claude auth login`. |
| DeepSeek, Kimi, Zhipu GLM, Qwen (Alibaba Cloud Model Studio, Beijing region), MiniMax, OpenRouter | Claude Code pointed at the provider's Anthropic-compatible endpoint | That provider's API key |
| Custom | Claude Code pointed at any Anthropic-compatible URL you enter | That endpoint's key |
| Codex | `codex app-server` | Your local `codex login` (**Connect** runs it), or an optional OpenAI API key |

Keys are entered in the Mac console (**…** > **AI Providers…**), stored in your
login Keychain, and never sent to the phone. Approvals, diffs and images work
the same on every provider. Sessions on providers whose default model cannot
see images do not accept images.

The model list per provider comes from the provider's API where one exists,
with a built-in list as fallback, and you can always type a model name.
Reasoning effort is offered only where the provider documents support for it.

**Adding a provider.** Any service with an Anthropic-compatible endpoint works
through **Custom** without code changes. To add it as a named preset, add a
`Preset` to `PRESETS` in `task_server/src/task_server/providers.py` (base URL,
default model, small model, whether it accepts images, where to get a key). If
it has a model-list endpoint or effort levels, add it to
`task_server/src/task_server/models.py`. Add tests next to the existing ones in
`task_server/tests/test_providers.py` and `test_models.py`. The Mac console
reads the provider list from the task server, so the app needs no change.

## Language support

By default the app follows the system language: Chinese on Chinese systems,
English on everything else. The **Language** setting can override it; the voice
switches right away, the interface text on the next launch. In English, the
gateway speaks English, understands English commands, and the agent is asked to
report in English.

English voice needs on-device recognition and synthesis on the iPhone, because
the Volcengine path is set up for Chinese only. If an English connection is not
using on-device speech, the gateway still works but shows a warning. The Mac
app's voice always goes through Volcengine, so use the iPhone for English voice.

A few things stay in Chinese: logs, code comments, the provider error messages
in the Mac console's AI Providers page, the retired SIP path, and some notes the
agent sees internally.

## Security model

Ahoy gives a phone the ability to make an agent run commands and change files
on your Mac. It is designed for your own devices on networks you trust. Read
this section before you expose it to anything else.

**Who can connect.** Every connection to the gateway must present
`WS_AUTH_TOKEN`. The gateway refuses to start on a non-loopback address without
one. The token is in your pairing code; anyone with the code can drive your
agent. To revoke a paired device, change the token in `.env`, restart the
gateway, and pair again.

**Transport.** The app talks to the gateway over plain `ws://`. On a LAN, the
token and everything you say are readable by others on that network. Tailscale
(WireGuard) and iroh (QUIC with TLS) encrypt the connection. Prefer them on any
network you do not fully control.

**What the phone can do:** create sessions in allowed folders, give
instructions, approve or deny requests, toggle auto-approve, read transcripts,
diffs and images, change the model, and ask for access to a folder.

**What the phone cannot do:** add or remove allowed folders, approve its own
access requests, see or change provider keys, or change provider settings.
Those endpoints on the task server only answer requests from the Mac itself
that carry a console token stored in `data/console_token`, and no gateway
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
  Treat the agent as able to read anything your macOS user can read.
- If the Ahoy repository itself is inside an allowed folder, the agent can read
  your `.env` and `data/` without asking. Keep the clone elsewhere.

**Approvals.** Tools fall into three tiers. Reading and searching, editing files
in the allowed folders, read-only git and running tests are allowed without
asking. Everything else (any other shell command, web fetches, git push,
deleting files) asks you each time. Red-line operations (disk-level commands,
shutdown and reboot, publishing packages) are refused even with auto-approve
on. With Codex, every command and every patch asks for approval, and an
approved command runs outside Codex's sandbox. Approval is per call: you approve
the specific command shown, not a category.

**Keys and secrets.**

- Third-party provider keys live only in your login Keychain, readable by
  `/usr/bin/security`. The task server passes them to the agent process through
  environment variables. They are not written to `.env`, the database, logs or
  command lines, and never reach the phone. When a third-party provider is
  used, `ANTHROPIC_API_KEY` is cleared so a real Anthropic key in your
  environment is not sent to that provider.
- `.env` holds the gateway token and your Volcengine credentials in plain text.
  Keep it at mode 600.
- `data/` holds the SQLite database with all transcripts, the console token,
  usage records and cached images. It is not encrypted.
- Changes to sensitive files (`.env`, private keys, names containing `secret`,
  `Local.xcconfig` and similar) are shown as line counts only and their content
  is not stored. This does not stop the agent from quoting such a file in its
  reply, or a shell command from printing it.

**What leaves your Mac.** Your instructions and the files the agent reads go to
the model provider of the session. With Volcengine, your audio or text goes to
Volcengine. With Bark, the first part of each report goes through the Bark
server you configured. With push, the gateway sends the push relay only an
opaque handle, the kind of notice (call, task done, waiting, missed, test) and
an opaque reference, never task text, reports or session names; the relay
passes a fixed notification to Apple. Your iPhone sends its Apple push token to
the relay, which keeps nothing. The relay's
[privacy statement](relay/README.md#privacy-statement) has the details, and you
can run your own.

**Trust in local software.** Any program running as your macOS user can read
`.env` and `data/console_token` and could drive the agent or approve folder
requests. Ahoy does not defend against software already running as you.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Operations

### `scripts/gatewayctl.sh`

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

### Logs

All in `~/Library/Logs/speech2agent/`:

| File | Content |
|---|---|
| `com.speech2agent.wsgateway.log` | The gateway. Times are UTC, time of day only, with ANSI color codes. The file is not rotated (it keeps growing; stop the gateway and delete it if it gets too big). |
| `com.speech2agent.taskserver.log` | The task server, same format. |
| `app.log` | The Mac app, in local time. Past 5 MB it starts a new file and keeps the previous one as `app.log.1`. The iPhone app writes its own `app.log` inside its container; get it with Xcode (Devices and Simulators, Download Container). |

Conversation content is not logged by default: what you said, what is read
aloud, instructions sent to the agent and session titles appear in these logs
only as a length (`<hidden, 42 chars>`), and the app log reduces project
folders and the gateway address to a rough form (folder name; LAN, Tailscale
or loopback). To see the text while debugging, set `LOG_CONVERSATION=true` in
`.env` and restart the gateway and the task server; the app logs the text only
in a Debug build. Turn it off again afterwards.

### Spending

The console's **Service Status** shows today's estimated Volcengine spend for the
gateway. It turns red at 80% of a cap, and paid calls stop at the cap until the
next day. Change the caps in `.env` and restart the gateway. The usage records
are in `data/usage/`; the amounts are estimates from unit prices, and your
Volcengine bill is the real number. Without Volcengine credentials the gateway
makes no paid calls and the spend stays at zero. The iPhone's direct Volcengine
synthesis has its own daily character limit in the app's settings.

In a call that uses Volcengine recognition, the phone streams audio to the Mac
for free, and the gateway opens a paid recognition request only while a voice
activity detector hears speech. A silent call costs nothing.

## Troubleshooting

| Symptom | What to check |
|---|---|
| The phone cannot connect | The card on the phone says why. "Gateway is off": turn on the switch in the console. Pairing no longer valid: the token changed, scan again. With Tailscale, the address must be the MagicDNS name (`*.ts.net`); a raw Tailscale IP is blocked by iOS without any trace in the gateway log. If `.env` binds a non-loopback address without a token, the gateway does not start at all: check `scripts/gatewayctl.sh status ws` and the gateway log. |
| The gateway does not start | Look at the end of `com.speech2agent.wsgateway.log`. Common causes: `WS_AUTH_TOKEN` empty with `WS_HOST=0.0.0.0`; another process on port 8092. Empty Volcengine keys do not stop it; the log only notes that cloud speech is off. |
| No session can start | There is no allowed folder yet. Add one in the console under **Allowed Folders…**. |
| The agent says it is not signed in | Open **…** > **AI Providers…** and click **Connect** on the Claude or Codex row. |
| No sound, text only | The banner says why. Cloud speech not set up: `VOLC_APP_ID` and `VOLC_ACCESS_TOKEN` are empty (or only one is set). On the iPhone, set Recognition and Speech to On This Phone; or add both keys to `.env` and run `scripts/gatewayctl.sh restart ws`. Volcengine quota used up: check the 2.0 quota in the Volcengine console (log code `45000292 quota exceeded`). `55000000 resource ID is mismatched`: the voice and resource are from different generations; use a 2.0 voice. Daily cap reached: see Spending. |
| Your voice is not picked up | Turn on Settings › Diagnostics: the session page then shows a small line with how many seconds of audio were sent and the current level. If the seconds do not grow, capture did not start; if the level stays near -90 dB or says "silent", only silence is sent. In the gateway log, search for `上行开始全 0` and `持续通话上行体检`. If it stays broken, hang up and use Hold to Talk. |
| The first sentence after entering a session is lost | In the gateway log, look at that sentence's request open time and whether the audio was re-sent. A slow network to Volcengine (TLS handshakes of several seconds) is a known cause. |
| The app freezes | Search `app.log` for `主线程卡住了`; the line names the last thing the main thread was doing. If iOS killed the app, there is a `0x8BADF00D` crash report on the device. |
| Task server behaves like old code | It is still the old process. The console says so; run `scripts/gatewayctl.sh restart task`. |
| The iPhone app no longer opens after a week | A free-account signature expired. Run it from Xcode again. |
| Xcode cannot register the bundle identifier | Set `AHOY_IOS_BUNDLE_ID` to your own value in `Local.xcconfig` (step 6). |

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
[`apps/Speech2Agent/README.md`](apps/Speech2Agent/README.md) describes the
debug launch arguments that drive the app without a microphone.

CI runs both Python suites and the Swift tests on every push and pull request
([`.github/workflows/tests.yml`](.github/workflows/tests.yml)).

## Repository layout

| Path | What it is |
|---|---|
| `apps/Speech2Agent/` | The iPhone and Mac apps (Xcode project and scheme `Speech2Agent`; the product is `Ahoy.app`). `project.yml` is the source of truth for the Xcode project. |
| `apps/IrohBridge/` | The optional iroh remote bridge (Swift package). |
| `voice_gateway/` | The WebSocket gateway (Python package `voice_gateway`). |
| `task_server/` | The task server (Python package `task_server`). |
| `scripts/` | Install and operations scripts. |
| `assets/icon/` | The app icon sources and the script that renders them. |
| `asterisk/`, `skill/`, and the SIP-related scripts | The retired SIP phone entry point. |

Internal names such as `speech2agent://`, `com.speech2agent.*`, the Keychain
service `speech2agent.provider` and the log folder keep the project's original
name. They are identifiers, not branding, and changing them would break
existing installs.

### The retired SIP entry point

Ahoy started as a softphone setup: a SIP app on the phone, Asterisk on the Mac,
and the gateway's AudioSocket server. It was replaced by the native app because
an audio channel cannot carry structured data, iOS does not receive SIP calls
in the background, and AudioSocket does not forward keypad tones. The code,
the `asterisk/etc/` templates and the scripts (`install-asterisk.sh`,
`deploy-asterisk-config.sh`, `verify-asterisk.sh`, `check-dtmf-path.sh`,
`phone.sh`, `bootstrap-env.sh`) are still in the repository but are not
maintained. `scripts/install-launchagents.sh asterisk gateway` and
`scripts/phone.sh on` start the SIP gateway again.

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
(AGPL-3.0-only). Third-party software that ships inside the apps is listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). You may use, modify and share it. If you distribute a modified
version, or let others use a modified version over a network, you must make the
complete corresponding source available under the same license. The maintainer
also offers the project under commercial licenses.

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
and [XcodeGen](https://github.com/yonaskolb/XcodeGen).
