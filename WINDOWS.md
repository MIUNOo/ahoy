# Ahoy on Windows (experimental)

The computer side of Ahoy is two Python services: the WebSocket gateway
(`voice_gateway`) and the task server (`task_server`), which runs Claude Code or
Codex. They were written for macOS. This page describes the first step of the
Windows port: both services run from source on Windows 10/11 (x64), their test
suites pass there, and the two safety boundaries have Windows rules.

There is no Windows app yet. You start the services from PowerShell and pair
the phone with a QR code printed in the terminal.

## Status

Works, and is covered by tests on a Windows runner (`.github/workflows/windows.yml`):

- Both services start, answer, and stop cleanly on Ctrl+C.
- Finding the `claude` / `codex` command (`.exe` and npm's `.cmd` shims), the
  sign-in flow, and stopping a command together with the processes it started.
- Secrets in the Windows Credential Manager.
- The folder allowlist and the command review (see "Safety rules" below).
- The pairing code in the terminal.

Not verified on a real Windows machine (the tests use stand-in programs): a
real `claude` or `codex` session end to end, sign-in in a browser, scanning the
code with a phone, and the Windows Firewall prompt.

Not there yet:

- The console window (choosing folders, approving requests from the computer,
  AI provider settings). The local management API exists; nothing on Windows
  calls it yet. Until then, allowed folders come from `ALLOWED_DIRS` in `.env`.
- Installer, tray icon, start at sign-in, automatic updates.
- The remote bridge (iroh). The phone must be on the same network as the
  computer, or reach it through Tailscale.
- A firewall rule. You allow the port by hand (see step 5).
- Sending images from the agent to the phone (it uses `sips`, a macOS tool).
- Log rotation while the service runs (logs rotate only at start).
- Translated messages: some texts still say "Mac".

## Run from source

You need Windows 10 or 11 (x64), Python 3.12, Git, and Claude Code or the Codex
CLI installed and signed in.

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
```

Two things differ from macOS:

- Set `PYTHONUTF8=1` (`$env:PYTHONUTF8 = "1"`). Some test helpers write files
  in the system code page. The services themselves do not need it.
- Give `task_server` a `--basetemp` outside your user profile. pytest's default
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
