# Security policy

## Supported versions

Ahoy has no numbered releases yet. Only the latest commit on the default branch
is supported. Fixes are not backported.

## Reporting a vulnerability

Please do not open a public issue for a security problem.

Report it privately through GitHub: open the repository's **Security** tab and
choose **Report a vulnerability**. Only the maintainer and you can see the
report. There is no security email address.

Please include what you found, how to reproduce it, which version (commit) you
tested, and what an attacker gains. Remove real tokens, keys, host names and IP
addresses from logs before you attach them.

Ahoy is maintained by one person in their spare time. Responses are best effort:
expect an acknowledgement within about two weeks, and a fix on a timeline that
depends on severity and on how much time the maintainer has. You will be
credited in the advisory unless you ask not to be.

## What Ahoy is, and what that means for scope

Ahoy is self-hosted. Everything runs on your own computer under your own user
account (a Mac, or a Windows PC with the experimental Windows version): a
WebSocket gateway, a task server bound to localhost, and the coding agent
(Claude Code or Codex) it starts. Your phone connects to the gateway over your
LAN, Tailscale, or, on a Mac, an iroh tunnel. There is no hosted service.

Because the gateway can make an agent run commands and change files on your
computer, the interesting attacks are the ones that let someone other than you drive
it, or let a paired device do more than it should.

### In scope

- Connecting to the gateway and dispatching work without a valid
  `WS_AUTH_TOKEN`, or starting the gateway on a non-loopback address without a
  token.
- Anything that lets the phone, or anything else that talks to the gateway,
  reach the local-only console endpoints of the task server: adding or removing
  allowed folders, or approving its own folder access request.
- On Windows, a web page, another device or a request without the window's key
  reading sessions from the Ahoy window's local page server, or allowing,
  denying or stopping something through it.
- Escaping the allowed-folders boundary with the file tools that it is meant to
  cover (Read, Write, Edit, NotebookEdit, MultiEdit) or with the working
  directory of a shell command, for example through `..`, symlinks or path
  case tricks.
- Running a tool that requires approval without one, or running a red-line
  command (disk-level operations, shutdown or reboot, publishing packages) even
  when auto-approve is on.
- Leaking third-party provider keys, the pairing token or the console token
  into logs, the SQLite database, HTTP or WebSocket responses, process
  arguments, or the phone.
- A `speech2agent://` link that repoints the app to another gateway or changes
  its token without the user confirming it.
- The iroh remote bridge accepting connections when no token is set, or
  forwarding to anything other than the local gateway.

### Out of scope

- Attacks that already require running code as your own user on that computer.
  Such code can read `.env`, the `data/` directory and your agent CLI logins
  anyway.
- Known limits that are documented in the README, in particular:
  - The connection between the app and the gateway is plain `ws://`. On a LAN
    the token travels unencrypted; Tailscale and iroh encrypt the transport.
  - The folder boundary is enforced for the file tools and the shell working
    directory, not for every argument of a shell command. Read-only commands
    that are approved automatically (such as `cat`, `ls` and `git log`) and the
    search tools can read files outside the allowed folders if they are given
    absolute paths.
  - Actions that you approved, including ones an agent was talked into by
    content it read (prompt injection).
  - On Windows: the installer is not code-signed, and the command review does
    not fully parse PowerShell or cmd. [WINDOWS.md](WINDOWS.md#command-review)
    lists what it does not cover.
- Bugs in Claude Code, Codex, Tailscale, iroh, Volcengine or a third-party
  model provider. Please report those upstream.
- The retired SIP and Asterisk entry point (`asterisk/`, `scripts/phone.sh` and
  related scripts). It is kept for reference and is not maintained.
- Denial of service from a device you have paired yourself.
