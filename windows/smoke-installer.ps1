# SPDX-License-Identifier: AGPL-3.0-only
# Smoke test of the Windows installer, for a throwaway machine (the CI runner).
#
#   pwsh -File windows/smoke-installer.ps1 -Installer build\windows-installer\Ahoy-Setup-....exe
#
# It installs for the current user, runs the installed launcher without a person, checks both
# services, the pairing page, a clean stop, the window launcher (no console window, its page server
# and its safety rules, a second start, Quit, start at sign-in), a reinstall that keeps the
# settings, and the uninstaller.
# It uses the real install and settings folders (%LOCALAPPDATA%\Programs\Ahoy, %LOCALAPPDATA%\Ahoy)
# and refuses to start if either exists: do not run it on a computer where Ahoy is installed.
#
# The connection secret the launcher generates is never printed: it is read from the settings file
# into an environment variable for scripts/ws-ping.py, masked in the CI log, and blanked in every
# log excerpt. Exit code 0 = passed.
param(
    [Parameter(Mandatory = $true)][string]$Installer,
    [int]$StartTimeoutSeconds = 240
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$repo = Split-Path -Parent $PSScriptRoot
$app = Join-Path $env:LOCALAPPDATA "Programs\Ahoy"
$data = Join-Path $env:LOCALAPPDATA "Ahoy"
$py = Join-Path $app "python\python.exe"
$pyw = Join-Path $app "python\pythonw.exe"
$runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$menu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Ahoy"
$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{6B0C2A5E-3F0B-4E61-9C55-2D7A1E0F9A31}_is1"
$tempBase = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
$project = Join-Path $tempBase "ahoy-smoke-project"
# Where the stand-in for the browser writes the addresses the window launcher opens.
$record = Join-Path $tempBase "ahoy-smoke-window.txt"
$TaskPort = 8091
$GatewayPort = 8092
$token = ""

$script:failed = $false
function Fail([string]$message) { Write-Host "FAIL: $message"; $script:failed = $true }
function Ok([string]$message) { Write-Host "ok: $message" }
function Section([string]$name) { Write-Host ""; Write-Host "=== $name" }
function Hide([string]$text) { if ($token) { return $text.Replace($token, "***") } else { return $text } }

function Wait-Until([scriptblock]$probe, [int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try { if (& $probe) { return $true } } catch { }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Run-Setup([string]$file, [string[]]$arguments, [int]$minutes = 15) {
    # Waits for the setup program itself (it waits for its own helper), not for anything it may start.
    $process = Start-Process -FilePath $file -PassThru -ArgumentList $arguments
    $null = $process.Handle
    if (-not $process.WaitForExit($minutes * 60000)) {
        & taskkill /PID $process.Id /T /F 2>$null | Out-Null
        return -1
    }
    return $process.ExitCode
}

function Launcher([string[]]$arguments) {
    # Runs the installed launcher and returns its output; the exit code is in $LASTEXITCODE.
    $output = & $py -I -m ahoy_launcher @arguments 2>&1 | Out-String
    return (Hide $output)
}

function Start-Ahoy([string[]]$extra) {
    # In a console of its own (hidden), the way the Start Menu entry gives it one.
    $process = Start-Process -FilePath $py -ArgumentList (@("-I", "-m", "ahoy_launcher", "run", "--no-ui") + $extra) `
        -WorkingDirectory $app -WindowStyle Hidden -PassThru
    $null = $process.Handle  # keep the handle, so the exit code can be read later
    return $process
}

function Start-Window([string[]]$extra) {
    # The way the Start Menu entry "Ahoy" runs it: pythonw.exe, which only starts the real launcher
    # (python.exe in a console without a window) and exits.
    $process = Start-Process -FilePath $pyw -ArgumentList (@("-I", "-m", "ahoy_launcher", "gui") + $extra) `
        -WorkingDirectory $app -PassThru
    $null = $process.Handle
    if (-not $process.WaitForExit(60000)) { Fail "pythonw.exe did not hand over within 60 seconds"; return $false }
    if ($process.ExitCode -ne 0) { Fail "pythonw.exe exited with code $($process.ExitCode)"; return $false }
    return $true
}

function Wait-Running {
    return (Wait-Until { & $py -I -m ahoy_launcher status *> $null; return ($LASTEXITCODE -eq 0) } $StartTimeoutSeconds)
}

function Autostart-Value {
    return (Get-ItemProperty -Path $runKey -Name "Ahoy" -ErrorAction SilentlyContinue).Ahoy
}

function Opened-Windows {
    if (Test-Path $record) { return @(Get-Content $record | Where-Object { $_.Trim() }) }
    return @()
}

function Installed-Processes {
    # Every process whose program file is inside the install folder.
    return @(Get-CimInstance Win32_Process | Where-Object {
            $_.ExecutablePath -and $_.ExecutablePath.StartsWith($app, [System.StringComparison]::OrdinalIgnoreCase) })
}

function Listening([int]$port) {
    return @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
}

function Show-Logs {
    foreach ($name in @("launcher.log", "task-server.log", "task-server.start.log", "ws-gateway.log", "ws-gateway.start.log")) {
        $path = Join-Path $data "logs\$name"
        if (Test-Path $path) {
            Write-Host "----- last lines of $name -----"
            Get-Content $path -Tail 60 -Encoding utf8 | ForEach-Object { Write-Host (Hide $_) }
        } else {
            Write-Host "----- $name was never written -----"
        }
    }
}

function Wait-Healthy([System.Diagnostics.Process]$process) {
    $up = Wait-Until {
        if ($process.HasExited) { return $true }
        & $py -I -m ahoy_launcher status *> $null
        return ($LASTEXITCODE -eq 0)
    } $StartTimeoutSeconds
    if (-not $up) { Fail "Ahoy did not become healthy within $StartTimeoutSeconds seconds"; return $false }
    if ($process.HasExited) { Fail "the launcher exited while starting (exit code $($process.ExitCode))"; return $false }
    return $true
}

if ((Test-Path $app) -or (Test-Path $data)) {
    Write-Host "Ahoy is already installed or has settings on this computer ($app / $data). This test is for a throwaway machine."
    exit 2
}
if (-not (Test-Path $Installer)) { Write-Host "No installer at $Installer"; exit 2 }
New-Item -ItemType Directory -Force -Path $project | Out-Null
$launcherProcess = $null

try {
    # ── 1. install ────────────────────────────────────
    Section "Install silently for the current user"
    $setupLog = Join-Path $tempBase "ahoy-setup.log"
    $code = Run-Setup $Installer @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER", "/LOG=`"$setupLog`"")
    if ($code -ne 0) {
        Fail "Setup exited with code $code"
        if (Test-Path $setupLog) { Get-Content $setupLog -Tail 40 | Write-Host }
        throw "install failed"
    }
    if (-not (Test-Path $py)) { throw "python.exe is not in $app after installing" }
    Ok "installed to $app"
    foreach ($file in @("unins000.exe", "manifest.txt", "LICENSE", "ahoy.ico", "WINDOWS.md")) {
        if (-not (Test-Path (Join-Path $app $file))) { Fail "missing in the install folder: $file" }
    }
    if (-not (Test-Path $uninstallKey)) { Fail "no per-user uninstall entry in the registry" } else { Ok "per-user uninstall entry (HKCU)" }
    if (Test-Path $data) { Fail "Setup created the settings folder; only the launcher should" }
    if (-not (Test-Path $pyw)) { Fail "pythonw.exe is not in the install folder" }
    $shell = New-Object -ComObject WScript.Shell
    # "Ahoy" opens the window without a console; "Ahoy (console)" is the troubleshooting entry.
    $expected = @{
        "Ahoy" = @($pyw, "-I -m ahoy_launcher gui"); "Ahoy (console)" = @($py, "-I -m ahoy_launcher")
    }
    foreach ($entry in $expected.GetEnumerator()) {
        $link = Join-Path $menu "$($entry.Key).lnk"
        if (-not (Test-Path $link)) { Fail "Start Menu entry missing: $($entry.Key)"; continue }
        $shortcut = $shell.CreateShortcut($link)
        if ($shortcut.TargetPath -ne $entry.Value[0] -or $shortcut.Arguments -ne $entry.Value[1]) {
            Fail "Start Menu entry '$($entry.Key)' runs: $($shortcut.TargetPath) $($shortcut.Arguments)"
        }
    }
    $entries = @(Get-ChildItem $menu -Filter *.lnk | ForEach-Object { $_.BaseName } | Sort-Object)
    if (($entries -join "|") -ne "Ahoy|Ahoy (console)|Uninstall Ahoy") { Fail "unexpected Start Menu entries: $($entries -join ', ')" }
    if (Autostart-Value) { Fail "Setup switched start at sign-in on; it must be off until the user asks" } else { Ok "start at sign-in is off after installing" }
    if (-not (Test-Path (Join-Path $menu "Uninstall Ahoy.lnk"))) { Fail "Start Menu entry missing: Uninstall Ahoy" }
    Ok "Start Menu entries: $((Get-ChildItem $menu -Filter *.lnk | ForEach-Object { $_.BaseName }) -join ', ')"
    Get-Content (Join-Path $app "manifest.txt") -TotalCount 3 | Write-Host

    # ── 2. what was installed ─────────────────────────
    Section "Installed files: no settings, tokens or keys"
    & $py -I (Join-Path $repo "windows\scan-bundle.py") $app
    if ($LASTEXITCODE -ne 0) { Fail "the secret scan of the installed files failed" }

    Section "Self-check with the installed Python (no system Python involved)"
    Write-Host (Launcher @("selfcheck"))
    if ($LASTEXITCODE -ne 0) { Fail "self-check failed" }
    $where = (& $py -I -c "import sys, task_server, voice_gateway, ahoy_launcher; print(sys.prefix); print(task_server.__file__)") -join " | "
    if ($where -notlike "*$app*") { Fail "the bundled Python is not self-contained: $where" } else { Ok "runs from $app" }

    # ── 3. folders the allowlist refuses ──────────────
    Section "Refused folders (drive root, user folder, AppData, Windows): nothing starts"
    foreach ($refused in @("C:\", $env:USERPROFILE, $env:LOCALAPPDATA, $env:SystemRoot, (Join-Path $project "does-not-exist"))) {
        $output = Launcher @("run", "--no-ui", "--folder", $refused)
        if ($LASTEXITCODE -ne 2) { Fail "folder '$refused' was not refused (exit code $LASTEXITCODE)`n$output" }
        else { Write-Host (($output -split "`r?`n" | Where-Object { $_ -match "Refused:" -or $_ -match "^\s{2}\S" } | Select-Object -Last 2) -join "`n") }
    }
    $documents = Join-Path $env:USERPROFILE "Documents"
    New-Item -ItemType Directory -Force -Path $documents | Out-Null
    $output = Launcher @("run", "--no-ui", "--folder", $documents)
    if ($LASTEXITCODE -ne 2 -or $output -notmatch "wide folder") { Fail "Documents was not held back for a second confirmation (exit code $LASTEXITCODE)" }
    else { Ok "Documents needs a second confirmation" }
    $envFile = Join-Path $data ".env"
    if (-not (Test-Path $envFile)) { throw "the launcher did not create $envFile" }
    $settings = @{}
    foreach ($line in (Get-Content $envFile -Encoding utf8)) {
        if ($line -match '^\s*([A-Z_]+)=(.*)$') { $settings[$Matches[1]] = $Matches[2] }
    }
    $token = $settings["WS_AUTH_TOKEN"]
    if (-not $token -or $token.Length -lt 32) { throw "no generated WS_AUTH_TOKEN in the settings" }
    # Tell the CI log to blank the secret wherever it might appear (the runner hides this line itself).
    if ($env:GITHUB_ACTIONS -eq "true") { Write-Host "::add-mask::$token" }
    if ($settings["ALLOWED_DIRS"]) { Fail "a refused folder ended up in ALLOWED_DIRS" } else { Ok "ALLOWED_DIRS is still empty after the refusals" }
    if ($settings["TASK_SERVER_HOST"] -ne "127.0.0.1") { Fail "TASK_SERVER_HOST is '$($settings["TASK_SERVER_HOST"])'" } else { Ok "first run wrote TASK_SERVER_HOST=127.0.0.1 and a new token (not shown)" }
    if (Installed-Processes) { Fail "a process is running after the refused runs" }

    # ── 4. start without a person ─────────────────────
    Section "Start Ahoy with one project folder"
    $launcherProcess = Start-Ahoy @("--folder", "`"$project`"")
    if (-not (Wait-Healthy $launcherProcess)) { throw "start failed" }
    Write-Host (Launcher @("status"))

    $health = Invoke-RestMethod -Uri "http://127.0.0.1:$TaskPort/health" -TimeoutSec 10
    $manifestLine = Get-Content (Join-Path $app "manifest.txt") -TotalCount 1
    Write-Host "task server /health: ok=$($health.ok) version=$($health.version) build=$($health.build) allowed folders=$($health.allowed_dirs)"
    if (-not $health.ok) { Fail "/health is not ok" }
    if ($health.allowed_dirs -ne 1) { Fail "expected exactly one allowed folder, got $($health.allowed_dirs)" }
    if ($manifestLine -notmatch [regex]::Escape("$($health.version) (build $($health.build),")) { Fail "the service reports a different version than the manifest: $manifestLine" }
    $denied = Invoke-WebRequest -Uri "http://127.0.0.1:$TaskPort/allowed-dirs" -TimeoutSec 10 -SkipHttpErrorCheck
    if ($denied.StatusCode -ne 403) { Fail "/allowed-dirs without the console token returned $($denied.StatusCode), expected 403" }
    else { Ok "the folder list cannot be read or changed without the local console token (403)" }

    $env:WS_AUTH_TOKEN = $token
    & $py -I (Join-Path $repo "scripts\ws-ping.py") "ws://127.0.0.1:$GatewayPort"
    if ($LASTEXITCODE -ne 0) { Fail "gateway check failed (exit code $LASTEXITCODE)" }

    $taskAddresses = @(Listening $TaskPort | ForEach-Object { $_.LocalAddress } | Sort-Object -Unique)
    $gatewayAddresses = @(Listening $GatewayPort | ForEach-Object { $_.LocalAddress } | Sort-Object -Unique)
    Write-Host "listening: task server on $($taskAddresses -join ', '); gateway on $($gatewayAddresses -join ', ')"
    if ($taskAddresses.Count -ne 1 -or $taskAddresses[0] -ne "127.0.0.1") { Fail "the task server must listen on 127.0.0.1 only" }
    if ($gatewayAddresses -notcontains "0.0.0.0") { Fail "the gateway is not reachable from the network (expected 0.0.0.0)" }

    # ── 5. pairing ────────────────────────────────────
    Section "Pairing code"
    # The launcher writes the page a few seconds after the services answer (it first prints the
    # firewall notes, which includes asking Windows for the network category).
    $pairingPage = Join-Path $data "run\pairing.html"
    if (-not (Wait-Until { Test-Path $pairingPage } 60)) { Fail "the launcher did not write the pairing page within 60 seconds" }
    $launcherLog = Get-Content (Join-Path $data "logs\launcher.log") -Raw -Encoding utf8
    if ($launcherLog -notmatch "Pairing code for \d+\.\d+\.\d+\.\d+:$GatewayPort") { Fail "the launcher did not announce the pairing code" }
    & $py -I (Join-Path $repo "windows\check-pairing-page.py") $data
    if ($LASTEXITCODE -ne 0) { Fail "the pairing page is wrong or missing" }
    $output = Launcher @("pair", "--no-open", "--no-pause")
    if ($LASTEXITCODE -ne 0 -or $output -notmatch "token=\*\*\*") { Fail "the 'pair' command failed (exit code $LASTEXITCODE)`n$output" }
    else { Ok "the 'pair' command works while Ahoy runs" }

    # ── 6. second copy ────────────────────────────────
    Section "A second copy refuses to start"
    $output = Launcher @("run", "--no-ui")
    if ($LASTEXITCODE -ne 1 -or $output -notmatch "already running") { Fail "second copy: exit code $LASTEXITCODE`n$output" } else { Ok "refused: already running" }

    # ── 7. stop ───────────────────────────────────────
    Section "Stop: clean shutdown, no process left"
    $before = Installed-Processes
    Write-Host "running from the install folder: $(($before | ForEach-Object { "$($_.Name)($($_.ProcessId))" }) -join ', ')"
    if ($before.Count -lt 3) { Fail "expected the launcher and two services, found $($before.Count) processes" }
    $output = Launcher @("stop")
    Write-Host $output.Trim()
    if ($LASTEXITCODE -ne 0 -or $output -notmatch "Ahoy has stopped") { Fail "'stop' did not stop Ahoy in order" }
    if (-not $launcherProcess.WaitForExit(30000)) { Fail "the launcher is still running after 'stop'" }
    Start-Sleep -Seconds 1
    $left = Installed-Processes
    if ($left) { Fail ("processes left behind: " + (($left | ForEach-Object { "$($_.Name)($($_.ProcessId))" }) -join ", ")) }
    else { Ok "no process from the install folder is running" }
    foreach ($port in @($TaskPort, $GatewayPort)) { if (Listening $port) { Fail "port $port is still listening" } }

    $logs = Join-Path $data "logs"
    $taskLog = Get-Content (Join-Path $logs "task-server.log") -Raw -Encoding utf8
    $gatewayLog = Get-Content (Join-Path $logs "ws-gateway.log") -Raw -Encoding utf8
    $launcherLog = Get-Content (Join-Path $logs "launcher.log") -Raw -Encoding utf8
    if ($taskLog -notmatch "Application shutdown complete") { Fail "the task server log has no clean-shutdown line" }
    if ($gatewayLog -notmatch "WS 网关已停止") { Fail "the gateway log has no clean-stop line" }
    if ($launcherLog -notmatch "The task service stopped\." -or $launcherLog -notmatch "The gateway stopped\.") { Fail "the launcher had to end a service by force" }
    else { Ok "both services shut down by themselves when asked" }
    foreach ($log in Get-ChildItem $logs -File) {
        if ((Get-Content $log.FullName -Raw -Encoding utf8) -match [regex]::Escape($token)) { Fail "the connection secret appears in $($log.Name)" }
    }
    if (($taskLog + $gatewayLog) -match "Traceback|UnicodeEncodeError") { Fail "a service log contains a traceback" }
    if ($launcherLog -notmatch "New-NetFirewallRule") { Fail "the launcher did not print the firewall instructions" }
    if ($launcherLog -notmatch "Neither Claude Code nor Codex is ready" -and $launcherLog -notmatch "installed") { Fail "the launcher did not report on Claude Code / Codex" }
    Write-Host "----- what the launcher window showed -----"
    Get-Content (Join-Path $logs "launcher.log") -Encoding utf8 | ForEach-Object { Write-Host (Hide $_) }
    if (Test-Path (Join-Path $data "run\pairing.html")) { Fail "the pairing page was not removed on stop" } else { Ok "the pairing page was removed" }

    # ── 8. the window launcher ────────────────────────
    Section "The window launcher (Start Menu entry 'Ahoy'): no console window, page server, second start, Quit"
    Remove-Item $record -ErrorAction SilentlyContinue
    $env:AHOY_UI_BROWSER_CMD = ConvertTo-Json -Compress @($py, "-I", (Join-Path $repo "windows\launcher\tests\fakes\record_browser.py"), $record)
    if (-not (Start-Window @())) { throw "the window launcher did not start" }
    if (-not (Wait-Running)) { Fail "Ahoy did not become healthy within $StartTimeoutSeconds seconds"; throw "window start failed" }
    $running = @(Installed-Processes)
    Write-Host "running from the install folder: $(($running | ForEach-Object { "$($_.Name)($($_.ProcessId))" }) -join ', ')"
    if ($running | Where-Object { $_.Name -eq "pythonw.exe" }) { Fail "pythonw.exe is still running; it should only start the launcher and leave" }
    if (@($running | Where-Object { $_.Name -eq "python.exe" }).Count -lt 3) { Fail "expected the launcher and two services, found $($running.Count) processes" }
    $windows = @(Get-Process -Id @($running | ForEach-Object { $_.ProcessId }) -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 })
    if ($windows) { Fail ("a process of Ahoy has a window: " + (($windows | ForEach-Object { "$($_.ProcessName)($($_.Id)) '$($_.MainWindowTitle)'" }) -join ", ")) }
    else { Ok "no process of Ahoy has a window (no console window)" }
    $launcherLog = Get-Content (Join-Path $data "logs\launcher.log") -Raw -Encoding utf8
    if ($launcherLog -match "Console: attached=yes, window=(none|hidden)\.") { Ok "the launcher's own report: $($Matches[0])" }
    else { Fail "the launcher did not report an invisible console: $(($launcherLog -split "`r?`n" | Where-Object { $_ -match 'Console:' }) -join ' ')" }
    if ($launcherLog -match "Tray icon added\.") { Ok "the tray icon was added" }
    elseif ($launcherLog -match "Tray icon not available here") { Write-Host "note: this machine has no notification area; the launcher runs without the tray icon" }
    else { Fail "the launcher said nothing about the tray icon" }
    if ((Opened-Windows).Count -ne 1) { Fail "expected the window to be opened exactly once, got $((Opened-Windows).Count)" }

    & $py -I (Join-Path $repo "windows\check-ui.py") check $data $record
    if ($LASTEXITCODE -ne 0) { Fail "the check of the window's page server failed" }

    # The fix of 2026-12-10: an allowed folder with no history that is not a git repository is a project.
    $projects = Invoke-RestMethod -Uri "http://127.0.0.1:$TaskPort/projects?refresh=true" -TimeoutSec 60
    if (@($projects.items | Where-Object { $_.name -eq "ahoy-smoke-project" }).Count -eq 1) { Ok "the allowed folder is in the project list the phone gets ($(@($projects.items).Count) item(s))" }
    else { Fail "the allowed folder is not in the project list: $(@($projects.items | ForEach-Object { $_.name }) -join ', ')" }

    $before = (@(Installed-Processes | ForEach-Object { $_.ProcessId }) | Sort-Object) -join ","
    if (-not (Start-Window @())) { Fail "the second start of the window launcher failed" }
    if (-not (Wait-Until { (Opened-Windows).Count -eq 2 } 30)) { Fail "the second start did not bring the window back (opened $((Opened-Windows).Count) time(s))" }
    Start-Sleep -Seconds 2
    $after = (@(Installed-Processes | ForEach-Object { $_.ProcessId }) | Sort-Object) -join ","
    if ($before -ne $after) { Fail "the second start changed the processes: $before -> $after" }
    else { Ok "a second start shows the window of the running copy; the same $(@($before -split ',').Count) processes run" }

    & $py -I (Join-Path $repo "windows\check-ui.py") quit $data $record
    if ($LASTEXITCODE -ne 0) { Fail "Quit through the page failed" }
    if (-not (Wait-Until { -not (Installed-Processes) } 60)) {
        Fail ("processes left after Quit: " + ((Installed-Processes | ForEach-Object { "$($_.Name)($($_.ProcessId))" }) -join ", "))
    } else { Ok "Quit ended the launcher and both services: no process from the install folder is running" }
    foreach ($port in @($TaskPort, $GatewayPort)) { if (Listening $port) { Fail "port $port is still listening after Quit" } }
    if (Test-Path (Join-Path $data "run\state.json")) { Fail "the state file is still there after Quit" }
    $launcherLog = Get-Content (Join-Path $logs "launcher.log") -Raw -Encoding utf8
    if ($launcherLog -notmatch "The task service stopped\." -or $launcherLog -notmatch "The gateway stopped\." -or $launcherLog -match "did not stop in time") {
        Fail "the window launcher had to end a service by force (the services did not get the request to stop)"
    } else { Ok "both services shut down by themselves when the window launcher asked them" }
    if ($launcherLog -notmatch "Ahoy has quit\.") { Fail "the launcher did not finish in order" }
    foreach ($log in Get-ChildItem $logs -File) {
        if ((Get-Content $log.FullName -Raw -Encoding utf8) -match [regex]::Escape($token)) { Fail "the connection secret appears in $($log.Name)" }
    }
    if ($launcherLog -match "\?t=") { Fail "an address with a ticket appears in launcher.log" }
    Write-Host "----- launcher.log of the window launcher -----"
    Get-Content (Join-Path $logs "launcher.log") -Encoding utf8 | ForEach-Object { Write-Host (Hide $_) }
    if (-not (Autostart-Value)) { Fail "the start-at-sign-in value was lost when Ahoy quit" }

    # ── 9. reinstall keeps the settings ───────────────
    Section "Install again over the old copy: settings are kept"
    $envHash = (Get-FileHash $envFile).Hash
    $code = Run-Setup $Installer @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER")
    if ($code -ne 0) { Fail "the second install exited with code $code" }
    if ((Get-FileHash $envFile).Hash -ne $envHash) { Fail "installing again changed the settings file" } else { Ok "same settings file (token and folders) after installing again" }
    if (Autostart-Value) { Ok "start at sign-in is still on after installing again" } else { Fail "installing again switched start at sign-in off" }

    # ── 10. uninstall while Ahoy runs ─────────────────
    Section "Uninstall while Ahoy is running (started the way sign-in starts it)"
    $opened = (Opened-Windows).Count
    if (-not (Start-Window @("--background"))) { throw "the start in the background failed" }
    if (-not (Wait-Running)) { Fail "Ahoy did not become healthy in the background"; throw "second start failed" }
    if ((Opened-Windows).Count -ne $opened) { Fail "a start in the background opened the window" } else { Ok "started in the background: services up, no window opened" }
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:$TaskPort/health" -TimeoutSec 10
    if ($health.allowed_dirs -ne 1) { Fail "the saved folder was not used on the second start" } else { Ok "started again with the saved folder" }
    $code = Run-Setup (Join-Path $app "unins000.exe") @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART") 5
    if ($code -ne 0) { Fail "the uninstaller exited with code $code" }
    if (-not (Wait-Until { -not (Test-Path $app) } 90)) {
        Fail "the program folder still exists after uninstalling"
        Get-ChildItem $app -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 20 | ForEach-Object { Write-Host "  left: $($_.FullName)" }
    } else { Ok "the program folder is gone" }
    $left = Installed-Processes
    if ($left) { Fail ("processes survived the uninstall: " + (($left | ForEach-Object { "$($_.Name)($($_.ProcessId))" }) -join ", ")) }
    else { Ok "no process from the install folder survived" }
    foreach ($port in @($TaskPort, $GatewayPort)) { if (Listening $port) { Fail "port $port is still listening after uninstalling" } }
    if (Autostart-Value) { Fail "the uninstaller left the start-at-sign-in value in the Run key" } else { Ok "the start-at-sign-in value was removed" }
    if (Test-Path $menu) { Fail "the Start Menu folder is still there" } else { Ok "Start Menu entries removed" }
    if (Test-Path $uninstallKey) { Fail "the uninstall entry is still in the registry" }
    if ((Test-Path $envFile) -and (Get-FileHash $envFile).Hash -eq $envHash -and (Test-Path (Join-Path $data "data"))) {
        Ok "the settings folder was kept, as documented ($data)"
    } else { Fail "the settings folder was changed or removed by the uninstaller" }
} catch {
    Fail "stopped early: $($_.Exception.Message)"
} finally {
    if ($script:failed) { Show-Logs }
    # Leave nothing running on the machine, whatever happened.
    foreach ($process in Installed-Processes) { & taskkill /PID $process.ProcessId /T /F 2>$null | Out-Null }
    if ($launcherProcess -and -not $launcherProcess.HasExited) { & taskkill /PID $launcherProcess.Id /T /F 2>$null | Out-Null }
    Remove-Item Env:WS_AUTH_TOKEN -ErrorAction SilentlyContinue
    Remove-Item Env:AHOY_UI_BROWSER_CMD -ErrorAction SilentlyContinue
    Remove-ItemProperty -Path $runKey -Name "Ahoy" -ErrorAction SilentlyContinue
}

Write-Host ""
if ($script:failed) { Write-Host "Installer smoke test FAILED"; exit 1 }
Write-Host "Installer smoke test passed"
exit 0
