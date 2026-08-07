# Speech2agent - make both services survive a reboot.
#
#   powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1
#
# Two halves, because the two services live on two different sides:
#   - voice-gateway  -> systemd unit inside WSL (same as Asterisk)
#   - task-server    -> Windows scheduled task at logon (it needs the claude CLI)
#
# No admin needed: a per-user logon task does not require elevation, and the
# systemd half runs as root inside WSL where we already have root.
#
# NOTE: ASCII-only on purpose. Windows PowerShell 5.1 decodes .ps1 with the
# system ANSI code page unless the file carries a UTF-8 BOM, so non-ASCII text
# here turns into a parse error.

$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Distro = 'Ubuntu-24.04'
$TaskName = 'Speech2agent task-server'
# pythonw.exe, not python.exe or a .cmd wrapper: a console process dies with
# 0xC000013A (STATUS_CONTROL_C_EXIT) when the logon session goes away, which is
# exactly how the task-server kept vanishing. pythonw has no console to be
# killed through. It needs no PYTHONPATH thanks to the .pth file that
# link-packages.ps1 drops into the venv.
$Pythonw = Join-Path $RepoRoot '.venv\Scripts\pythonw.exe'

function To-WslPath([string]$WindowsPath) {
    $full = (Resolve-Path $WindowsPath).Path
    $drive = $full.Substring(0, 1).ToLower()
    return '/mnt/' + $drive + $full.Substring(2).Replace('\', '/')
}

Write-Host '== Speech2agent autostart =='
Write-Host ''

# ---- 1. voice-gateway as a systemd unit inside WSL ----
Write-Host '[1/3] voice-gateway -> systemd (WSL)'
$script = (To-WslPath $RepoRoot) + '/scripts/install-gateway-service.sh'
# Do NOT use 2>&1 on a native exe here. PowerShell 5.1 wraps each stderr line
# in an ErrorRecord (NativeCommandError), which with $ErrorActionPreference =
# 'Stop' aborts the script even when the exe exited 0 - and systemd writes its
# perfectly normal "Created symlink" notice to stderr.
& wsl.exe -d $Distro -u root -- bash $script
if ($LASTEXITCODE -ne 0) { throw 'Failed to install the gateway service.' }

# ---- 2. task-server as a logon scheduled task ----
Write-Host ''
Write-Host '[2/3] task-server -> scheduled task (Windows)'

if (-not (Test-Path $Pythonw)) { throw "Missing $Pythonw" }

# Make sure the packages are importable without PYTHONPATH, otherwise pythonw
# has no way to find them.
& powershell.exe -NoProfile -ExecutionPolicy Bypass `
    -File (Join-Path $PSScriptRoot 'link-packages.ps1') | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Failed to link the packages into the venv.' }

# Kill any hand-started instance first, otherwise the port is taken and the
# task will start into an immediate failure.
$existing = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
            Where-Object { $_.CommandLine -like '*task_server*' }
if ($existing) {
    $existing | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Write-Host '      stopped hand-started instance'
    Start-Sleep -Seconds 2
}

$action = New-ScheduledTaskAction -Execute $Pythonw -Argument '-m task_server' `
    -WorkingDirectory $RepoRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -Hidden

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host '      removed previous task'
}

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Description 'Speech2agent task queue and Claude Code executor.' | Out-Null
Write-Host "      registered: $TaskName (runs at logon)"

Start-ScheduledTask -TaskName $TaskName
Write-Host '      started'

# ---- 3. verify ----
Write-Host ''
Write-Host '[3/3] verifying'

$ok = $true
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8091/health' -TimeoutSec 2
        break
    } catch { $health = $null }
}
if ($health) {
    Write-Host '      task-server: responding'
} else {
    Write-Host '      task-server: NOT responding' -ForegroundColor Red
    Write-Host '      Check: Get-ScheduledTaskInfo -TaskName "Speech2agent task-server"'
    $ok = $false
}

$gw = (& wsl.exe -d $Distro -u root -- systemctl is-active speech2agent-gateway) -join ''
if ($gw.Trim() -eq 'active') {
    Write-Host '      voice-gateway: active'
} else {
    Write-Host "      voice-gateway: $gw" -ForegroundColor Red
    $ok = $false
}

Write-Host ''
if ($ok) {
    Write-Host 'Both services now start automatically.' -ForegroundColor Green
    Write-Host ''
    Write-Host 'One caveat: WSL itself must be running for the gateway to come up.'
    Write-Host 'vmIdleTimeout=-1 in .wslconfig normally covers that - confirm with'
    Write-Host 'check-wsl-idle.ps1, and only if it fails install-wsl-keepalive.ps1.'
    Write-Host ''
    Write-Host 'You still need phone.ps1 on to point the agent at a project.'
} else {
    Write-Host 'Something did not come up - see above.' -ForegroundColor Red
    exit 1
}
