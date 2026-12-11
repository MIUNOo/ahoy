# Ahoy on Windows (experimental)

The computer side of Ahoy is two Python services: the WebSocket gateway
(`voice_gateway`) and the task server (`task_server`), which runs Claude Code or
Codex. They were written for macOS. This page describes the Windows port: an
installer for Windows 10/11 (x64) that needs no Python on the computer, a small
launcher that starts the two services and shows the pairing code, and the
Windows rules of the two safety boundaries.

There is no Windows app with windows and buttons yet. Ahoy runs in one console
window; you choose the project folder in a normal folder dialog and pair the
phone with a QR code shown in your browser.

## Install

You need Windows 10 or 11 (x64) and Claude Code or the Codex CLI, installed and
signed in. You do not need Python, Git or administrator rights. The installer
is a test build and is **not code-signed**.

1. Run `Ahoy-Setup-<version>-<build>-<commit>.exe`. Windows SmartScreen shows
   "Windows protected your PC" because the file is unsigned: choose **More
   info**, then **Run anyway**. (If your browser held the download back, choose
   Keep.) Setup installs for your account only, into
   `%LOCALAPPDATA%\Programs\Ahoy`, and adds an **Ahoy** folder to the Start Menu.
2. Start **Ahoy** from the Start Menu (Setup offers to do it). A console window
   opens. Keep it open: closing it stops Ahoy.
3. The first time, a folder dialog asks for **the project folder the agent may
   work in**. Choose the folder of one project. The agent can read and change
   files only inside the folders chosen here. A drive, your user folder,
   `AppData`, Windows and Program Files are refused, and the window says why;
   Documents, Desktop and other wide folders need you to type `yes`. You can add
   more folders now or later.
4. The window then says whether it found Claude Code and Codex and whether they
   are signed in. If neither is ready it shows the command to install or sign
   in; Ahoy starts anyway, and tasks work once one of them is ready (press `R`
   to check again).
5. When Windows Firewall asks whether **Python** may accept connections, choose
   **Allow** for private networks. Ahoy cannot add the rule itself, because it
   runs without administrator rights. If no question appears and the phone
   cannot connect, open PowerShell **as administrator** and run:

   ```powershell
   New-NetFirewallRule -DisplayName "Ahoy gateway" -Direction Inbound -Protocol TCP -LocalPort 8092 -Action Allow -Profile Private
   ```

   The rule is for private networks. If Windows treats your Wi-Fi as a public
   network, set it to Private (Settings › Network & internet › Wi-Fi › your
   network); the window warns you when it sees a public network.
6. Your browser opens a page with the **pairing code**. With the iPhone on the
   same Wi-Fi, scan it with the Camera and tap the Ahoy link. The code is a
   password: do not share it, and close the page when the phone is paired. The
   page is a file on your computer, not a web page; it is deleted when Ahoy
   stops.

In the Ahoy window, press a key:

| Key | What it does |
| --- | --- |
| `P` | open the pairing code in the browser again |
| `T` | draw the pairing code in the window instead (shows the secret link) |
| `F` | add or remove folders the agent may work in, then restart the services |
| `L` | open the folder with the log files |
| `R` | restart the services and look for Claude Code / Codex again |
| `Q` | stop Ahoy and close |

Start Menu entries: **Ahoy** (start), **Ahoy pairing code**, **Ahoy folders**,
**Stop Ahoy**, **Uninstall Ahoy**. Only one copy of Ahoy runs at a time; a
second start tells you so. Stopping (key `Q`, "Stop Ahoy", closing the window,
or ending it in Task Manager) also ends everything Ahoy started, including a
running agent.

Where things are:

| What | Where |
| --- | --- |
| The program (its own Python, the services, the launcher) | `%LOCALAPPDATA%\Programs\Ahoy` |
| Your settings (`.env`: the connection secret, the folder list) | `%LOCALAPPDATA%\Ahoy\.env` |
| The services' data (task history, console token) | `%LOCALAPPDATA%\Ahoy\data` |
| Log files (`launcher.log` is a copy of the window) | `%LOCALAPPDATA%\Ahoy\logs` |

Installing a newer version replaces the program and keeps your settings, so the
phone stays paired. **Uninstall Ahoy** stops Ahoy and removes the program
folder. It then asks whether to delete `%LOCALAPPDATA%\Ahoy` as well; the
default is No, and a silent uninstall never deletes it. Delete that folder
yourself to remove the connection secret, the folder list, the task history and
the logs.

If something goes wrong, the window stays open and shows the last lines of the
log of the service that failed. A port that is already in use (8091 or 8092) is
named before anything starts. You can add other options from `.env.example` to
`%LOCALAPPDATA%\Ahoy\.env`; the launcher keeps lines it does not manage. Do not
put a folder into `ALLOWED_DIRS` by hand unless you mean it: the launcher checks
folders, the file does not.

The installer is built by `.github/workflows/windows-installer.yml`
(`windows/build-installer.ps1`): python-build-standalone CPython 3.12 and every
package pinned by sha256, the same versions as the macOS bundle. The same
workflow installs it on the runner, starts it without a person, checks both
services and the pairing page, stops it, and uninstalls it
(`windows/smoke-installer.ps1`).

## Status

Works, and is covered by tests on a Windows runner (`.github/workflows/windows.yml`
and `windows-installer.yml`):

- Both services start, answer, and stop cleanly on Ctrl+C or when the launcher
  asks them to.
- The installer: per-user install, start, stop with no process left behind,
  reinstall keeping the settings, uninstall.
- The launcher: first-run settings, folder choice through the allowlist check,
  one copy at a time, the pairing page, legible failures.
- Finding the `claude` / `codex` command (`.exe` and npm's `.cmd` shims), the
  sign-in flow, and stopping a command together with the processes it started.
- Secrets in the Windows Credential Manager.
- The folder allowlist and the command review (see "Safety rules" below).
- The pairing code in the terminal.

Not verified on a real Windows machine (the tests use stand-in programs and a
runner without a desktop): a real `claude` or `codex` session end to end,
sign-in in a browser, scanning the code with a phone, the Windows Firewall
prompt, the SmartScreen warning, the folder dialog and the key presses in the
window.

Not there yet:

- A console with windows and buttons (approving requests from the computer, AI
  provider settings). The local management API exists; nothing on Windows calls
  it yet. Allowed folders come from `ALLOWED_DIRS`, which the launcher manages.
- Code signing, tray icon, start at sign-in, automatic updates.
- The remote bridge (iroh). The phone must be on the same network as the
  computer, or reach it through Tailscale.
- A firewall rule. You allow the port by hand (see step 5 of "Install").
- Sending images from the agent to the phone (it uses `sips`, a macOS tool).
- Log rotation while the service runs (logs rotate only at start).
- Translated messages: the launcher is in English only, the services' log lines
  are in Chinese, and some texts still say "Mac".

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

   Only the gateway port (8092) needs to be reachable. Keep the task server on
   `127.0.0.1`.

6. Pair the phone. With the phone on the same Wi-Fi:

   ```powershell
   .venv\Scripts\python -m voice_gateway.pair
   ```

   Scan the code with the iPhone camera. The output contains the connection
   secret, so do not run it where others can see the screen. If the camera does
   not read the code, try `--style blocks --invert` or `--style ascii`. If the
   address is wrong (several network adapters), pass `--host 192.168.1.20`.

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

The phone can ask for a folder; it can never add or approve one. Adding and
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
