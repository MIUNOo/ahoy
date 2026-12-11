# SPDX-License-Identifier: AGPL-3.0-only
# Smoke test of the Windows installer, for a throwaway machine (the CI runner).
#
#   pwsh -File windows/smoke-installer.ps1 -Installer build\windows-installer\Ahoy-Setup-....exe
#
# It installs for the current user, runs the installed launcher without a person, checks both
# services, the pairing page, a clean stop, a reinstall that keeps the settings, and the uninstaller.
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
$menu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Ahoy"
$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{6B0C2A5E-3F0B-4E61-9C55-2D7A1E0F9A31}_is1"
$tempBase = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
$project = Join-Path $tempBase "ahoy-smoke-project"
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
    $shell = New-Object -ComObject WScript.Shell
    $expected = @{
        "Ahoy" = "-I -m ahoy_launcher"; "Ahoy pairing code" = "-I -m ahoy_launcher pair"
        "Ahoy folders" = "-I -m ahoy_launcher folders"; "Stop Ahoy" = "-I -m ahoy_launcher stop"
    }
    foreach ($entry in $expected.GetEnumerator()) {
        $link = Join-Path $menu "$($entry.Key).lnk"
        if (-not (Test-Path $link)) { Fail "Start Menu entry missing: $($entry.Key)"; continue }
        $shortcut = $shell.CreateShortcut($link)
        if ($shortcut.TargetPath -ne $py -or $shortcut.Arguments -ne $entry.Value) {
            Fail "Start Menu entry '$($entry.Key)' runs: $($shortcut.TargetPath) $($shortcut.Arguments)"
        }
    }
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
    else { Ok "'Ahoy pairing code' works while Ahoy runs" }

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
    if ($launcherLog -notmatch "The task server stopped\." -or $launcherLog -notmatch "The gateway stopped\.") { Fail "the launcher had to end a service by force" }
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

    # ── 8. reinstall keeps the settings ───────────────
    Section "Install again over the old copy: settings are kept"
    $envHash = (Get-FileHash $envFile).Hash
    $code = Run-Setup $Installer @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER")
    if ($code -ne 0) { Fail "the second install exited with code $code" }
    if ((Get-FileHash $envFile).Hash -ne $envHash) { Fail "installing again changed the settings file" } else { Ok "same settings file (token and folders) after installing again" }

    # ── 9. uninstall while Ahoy runs ──────────────────
    Section "Uninstall while Ahoy is running"
    $launcherProcess = Start-Ahoy @()
    if (-not (Wait-Healthy $launcherProcess)) { throw "second start failed" }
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
    if (-not $launcherProcess.WaitForExit(15000)) { Fail "the launcher is still running after uninstalling" }
    foreach ($port in @($TaskPort, $GatewayPort)) { if (Listening $port) { Fail "port $port is still listening after uninstalling" } }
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
}

Write-Host ""
if ($script:failed) { Write-Host "Installer smoke test FAILED"; exit 1 }
Write-Host "Installer smoke test passed"
exit 0
