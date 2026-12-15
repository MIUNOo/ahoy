# Ahoy! privacy policy

English · [简体中文](PRIVACY.zh-CN.md)

Effective date: December 15, 2026

This policy covers the Ahoy! iPhone app, the Ahoy! apps for the Mac and for
Windows with their local services (the Windows app is experimental), and the
push relay that the developer runs. "Your computer" below means the Mac or the
Windows PC on which you run Ahoy. Ahoy is an open-source project maintained by
one individual (GitHub: MIUNOo), not by a company. The source code is public,
so you can check what is written here against what the software does.

## Summary

- **No account, no analytics, no ads, no tracking.** The apps contain no
  analytics or crash-reporting SDK, and the developer runs no server that
  receives your instructions, your voice, your code or your agent's reports.
- **Your content goes between your iPhone and your own computer.** From your
  computer, the coding agent you chose (Claude Code or Codex) sends it to the
  AI provider you chose, under your own account with that provider.
- **The one thing the developer's server touches** is the push relay. So that
  your computer can ring your iPhone, the relay receives your iPhone's Apple
  push token, and later a request to wake that iPhone. It does not store the
  token and never receives the content of your tasks. Because the token passes
  through the developer's server, the app's App Store privacy label declares
  it: Device ID, used for app functionality, not linked to your identity and
  not used for tracking. Details are [below](#the-push-relay).
- Some other parties are involved in carrying data or providing services you
  turn on: Apple, the AI provider you chose, the iroh relay network for remote
  connections, and Volcengine if you enable cloud speech. They are listed under
  [Other parties](#other-parties-that-receive-data).

## What stays on your devices

**On your iPhone**

- The pairing information for your computer (its address and the gateway
  token), your settings, and a log file, all inside the app's own storage.
- In the Keychain: the push handle described below and, if you entered them,
  your Volcengine credentials for speech synthesis.
- Speech recognition and speech synthesis run on the phone when the phone
  supports it (iOS 26 or later for recognition). In that case your audio does
  not leave the iPhone; only the recognised text is sent to your computer.
- Photos you choose to send go to your computer. Images your agent sends you
  are saved to your photo library only when you ask for it.

**On your Mac**

| Location | Content |
|---|---|
| `~/Library/Application Support/Ahoy/` | Settings (including the gateway token and, if you set them, Volcengine credentials), the session database with all transcripts and diffs, cached images, usage records, the list of phones registered for push, and the remote service's key. Not encrypted. |
| `~/Library/Logs/speech2agent/` | Logs of the app and its services. By default they do not contain what you said, what was read to you, your instructions or session titles; a debugging setting (`LOG_CONVERSATION`) turns that on. |
| Login Keychain, service `speech2agent.provider` | API keys of third-party AI providers, if you entered any. |

If you run Ahoy from a clone of the repository instead of the downloaded app,
the same files are in the repository's `.env` and `data/`.

**On your Windows PC**

| Location | Content |
|---|---|
| `%LOCALAPPDATA%\Ahoy\` | Settings (the gateway token, the list of folders the agent may work in and, if you set them, Volcengine credentials), the session database with all transcripts and diffs, cached images, usage records, the list of phones registered for push, three yes/no facts the Ahoy window remembers, and the window's own browser profile. Not encrypted. |
| `%LOCALAPPDATA%\Ahoy\logs\` | Logs of the app and its services, with the same default and the same debugging setting as on the Mac. |
| Windows Credential Manager, entries beginning `speech2agent.` | API keys of third-party AI providers, and the Volcengine and Bark secrets, if you stored any there. |

The Ahoy window on Windows is a page that the app serves to the PC itself
(on `127.0.0.1`) and shows in Microsoft Edge, which is part of Windows. The
page loads nothing from the network.

**Between the iPhone and your computer.** The apps talk directly to each other:
over your local network, over Tailscale if you use it, or, with a Mac, over an
iroh tunnel. On a local network the connection is not encrypted (`ws://`), so
other people on that network could read it. iroh and Tailscale encrypt it. The
developer is not in this path.

## The push relay

Apple only delivers push notifications sent with the app developer's key, so
your computer cannot wake your iPhone by itself. The push relay is a small
service, run by the developer and hosted on Cloudflare, that does this one job.
It is used only by builds that include push (for example the TestFlight build),
and only while **Callbacks** in the iPhone settings is not set to Off. The
Windows app uses it in the same way as the Mac app.

**What it receives from your iPhone:** the device token Apple issued to the app
for push notifications (and, where calls are available, the PushKit token for
incoming calls), the kind of token, the Apple push environment and the app's
bundle identifier. The relay encrypts the token into a *handle* that only the
relay can open and returns it to your iPhone. The relay does not keep the token
or the handle. Your iPhone gives the handle to your own computer.

**What it receives from your computer** when the agent needs you: the handle;
whether this is a call or a notice; for a notice, its kind (task done, waiting
for you, missed call, test); a time limit; and three opaque references (a task
id, a ring id and a short fingerprint of the pairing). It does **not** receive
task text, reports, session names, file names, audio or code.

**What it sends to Apple:** the device token and a notification built from a
fixed template, together with the opaque references. The words you see in the
notification come from the app itself, not from the relay.

**What it keeps, and for how long**

- Rate-limit counters, in memory only, keyed by a one-way keyed hash (HMAC) of
  the device token or of the caller's IP address. The longest counting window
  is 24 hours.
- A replay-protection list of request nonces (random numbers), in memory, for
  about four minutes.
- Log lines with the request method, route, kind of push, kind of handle, Apple
  push environment, result code and latency. They never contain a token,
  handle, secret, the opaque references or an IP address. Stored logging on
  Cloudflare is switched off; the developer can watch log lines live while
  diagnosing a problem.
- If a device is abused to send pushes, the developer may block it by adding a
  one-way hash of its token to a deny list.

There are no accounts and there is no database of devices. Like every web
service, the relay necessarily sees the IP address of whoever connects to it
while it handles the request. Cloudflare, as the hosting provider, processes
the requests on the developer's behalf and under its own privacy policy.

If you build the app yourself you can run your own relay; see
[`relay/README.md`](relay/README.md).

## Other parties that receive data

None of these parties receive data from the developer. They receive it from
your devices, because of a choice you made or because the feature cannot work
otherwise. Their own terms and privacy policies apply.

**The AI provider you chose (from your computer).** Ahoy starts the `claude` or
`codex` command-line tool on your computer. Your instructions (as text), images
you attach, and the project files and command output the agent reads are sent
by that tool to the provider of the session: Anthropic (Claude Code), OpenAI
(Codex), or a third-party provider you set up with your own API key (DeepSeek,
Moonshot AI/Kimi, Zhipu, Alibaba Cloud Model Studio/Qwen, MiniMax, OpenRouter,
or a custom endpoint you entered). This happens under your own account or key
with that provider. Several of these providers operate in mainland China.
Before the iPhone app connects to your computer for the first time it asks you
to agree to this; you can read it again in the app's settings under Privacy.
The command-line tools are separate products and may send their own usage data
to their makers. That includes the copy of Claude Code inside the Windows
installer, which Ahoy starts when it finds none of your own that it can use.

**Apple.** Apple delivers push notifications (and so receives what the relay
sends, as described above). On-device speech recognition downloads its language
model from Apple. The app reads your App Store storefront country to decide
whether the system call screen may be used; the result stays on the phone. If
you install the app through TestFlight or the App Store, Apple may share crash
reports, usage statistics and any feedback you submit with the developer, under
Apple's terms and your device's sharing settings.

**iroh relays, run by n0 (remote connections only).** The remote service exists
in the Mac app only. If you turn it on and your iPhone cannot reach your Mac
directly, the connection is set up through the public iroh relay and
address-lookup servers operated by n0, the company behind iroh. The connection
is encrypted end to end between your iPhone and your Mac, so these servers
cannot read it. They can see the IP addresses of your devices, the public
identifiers (endpoint IDs) of the two ends, and when and how much data flows.
The developer does not operate these servers and does not know what they log.
You can set your own iroh relay in the Mac console; address lookup may still
use n0's service.

**Volcengine (only if you enable cloud speech).** Volcengine is a cloud speech
service of ByteDance, used with your own account and credentials. If you set it
up on your computer, audio of your speech (when it is not recognised on the
phone) and the text to be spoken are sent to Volcengine from your computer. If
you choose Volcengine synthesis on the iPhone, the text to be spoken is sent to
Volcengine directly from the phone. It is off unless you configure it.

**Others you may set up yourself.** Bark, if you configured it, receives the
first part of each report through the Bark server you chose. Tailscale, if you
use it, carries the connection under Tailscale's terms. The Mac app checks for
updates once a day by downloading a feed from GitHub. The Windows app does not
check for updates. Its window is displayed by Microsoft Edge, which Ahoy starts
with a separate profile and with sync, background networking and component
updates switched off; Edge is Microsoft's software, and Microsoft's terms apply
to it. If Edge is not found, the page opens in your default browser instead.

## Permissions

| Permission | Why |
|---|---|
| Microphone (iPhone and Mac) | To record what you say to your agent, while you hold the talk button or during a call. |
| Camera (iPhone) | To take a photo that you send to your agent. Used only when you choose it. |
| Photos, add only (iPhone) | To save an image your agent sent you. Ahoy cannot read your library; photos you send are picked through the system picker. |
| Local network (iPhone and Mac) | To connect the iPhone to your Mac on the same network. |
| Notifications (iPhone) | To tell you that a task finished or is waiting for you. |

Every permission can be refused or withdrawn in the system settings. Without
the microphone you can still use Ahoy by typing and reading.

The Windows app uses no microphone or camera. Windows Firewall may ask whether
to allow incoming connections on private networks; the iPhone needs this to
reach the PC. When a session needs your approval the app shows a Windows
notification with the session's title and the name of the tool, never the
command or the file; you can switch it off in the app's menu.

## Children

Ahoy is a tool for software developers. It is not directed at children, and the
developer does not knowingly collect information from children.

## Deleting your data

- **iPhone:** delete the app. To withdraw the push registration first, set
  **Callbacks** to Off in the app's settings before deleting it. iOS may keep
  an app's Keychain entries after the app is deleted; they stay on the device.
- **Mac:** turn Ahoy off in System Settings › General › Login Items, quit the
  app and move it to the Trash. Then delete `~/Library/Application Support/Ahoy/`
  and `~/Library/Logs/speech2agent/`, and the `speech2agent.provider` items in
  Keychain Access.
- **Windows:** choose **Uninstall Ahoy** in the Start Menu and answer Yes when
  it asks whether to delete your settings and data, or delete
  `%LOCALAPPDATA%\Ahoy` yourself afterwards. Then delete the entries beginning
  `speech2agent.` in Credential Manager (Control Panel › Credential Manager ›
  Windows Credentials).
- **The push relay:** there is nothing to delete. It keeps no token, no handle
  and no account; its counters expire by themselves within 24 hours.
- **Other parties:** data that went to your AI provider, Volcengine or other
  services is held under your account with them. Use their tools to delete it.

## Changes to this policy

This file lives in the project's public repository, and its history shows every
change. If the way Ahoy handles data changes in a way that matters, this file
is updated before or together with the release that makes the change, and the
effective date above changes with it. The change of December 15, 2026 added
the Windows app.

## Contact

Questions about this policy: write to <ahoyahoydev@gmail.com>, or open an issue at
<https://github.com/MIUNOo/ahoy/issues>. Issues are public, so do not include
personal information there. Security problems should be reported privately as
described in [SECURITY.md](SECURITY.md).
