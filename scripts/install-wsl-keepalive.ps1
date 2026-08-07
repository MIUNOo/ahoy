# Speech2agent - keep the WSL VM alive so Asterisk and the gateway keep running.
#
# WSL2 shuts the whole VM down once no client process is attached, which takes
# systemd, Asterisk and the voice gateway with it. Symptoms, in the order you
# will meet them:
#   - the softphone registers fine right after you run any wsl.exe command,
#     then starts returning SIP 408 a minute later
#   - the gateway log shows it "cleanly exiting" every ~20 seconds - it did not
#     crash, the VM under it vanished
#
# FIRST try .wslconfig: vmIdleTimeout=-1 plus instanceIdleTimeout=-1 tell WSL
# never to reap an idle VM, and then none of this is needed. Run
# scripts\check-wsl-idle.ps1 to find out whether it works on your build - it
# is documented but reported not to take effect on some versions.
#
# If it does not hold, install this. It parks ONE hidden pythonw process that
# holds a WSL session open and restarts it if it ever dies. It does NOT poll:
# the earlier version woke powershell.exe every 5 minutes and flashed a console
# window each time, which is exactly the annoyance this replaces.
#
# Run WITHOUT admin - a per-user task needs no elevation.
#   powershell -ExecutionPolicy Bypass -File scripts\install-wsl-keepalive.ps1
#
# NOTE: ASCII-only on purpose (Windows PowerShell 5.1 / ANSI code page).

param([switch]$Uninstall)

$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Distro = 'Ubuntu-24.04'
$TaskName = 'Speech2agent WSL Keepalive'
$Pythonw = Join-Path $RepoRoot '.venv\Scripts\pythonw.exe'
$Anchor = Join-Path $PSScriptRoot 'wsl_anchor.py'

function Get-AnchorProcesses {
    @(Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
      Where-Object { $_.CommandLine -like '*wsl_anchor.py*' })
}

function Stop-Anchors {
    Get-AnchorProcesses | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    # the sleep it was holding open goes away with it
    Get-CimInstance Win32_Process -Filter "Name = 'wsl.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*sleep infinity*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

if ($Uninstall) {
    Write-Host '== Removing the WSL keepalive =='
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host '  task: removed'
    } else {
        Write-Host '  task: was not installed'
    }
    Stop-Anchors
    Write-Host '  anchor: stopped'
    Write-Host ''
    Write-Host 'WSL will now shut itself down when idle unless .wslconfig says otherwise.'
    return
}

Write-Host '== Speech2agent WSL keepalive =='

if (-not (Test-Path $Pythonw)) { throw "Missing $Pythonw - create the venv first." }
if (-not (Test-Path $Anchor)) { throw "Missing $Anchor" }

# One anchor is enough; clear any leftovers before starting a fresh one.
Stop-Anchors

$action = New-ScheduledTaskAction -Execute $Pythonw `
    -Argument "`"$Anchor`" --distro $Distro" -WorkingDirectory $RepoRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host '  removed previous task'
}

Register-ScheduledTask -TaskName $TaskName `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Holds one WSL session open so Asterisk and the gateway stay up. No polling, no console window.' | Out-Null
Write-Host '  task: registered (at logon only - it stays resident, no polling)'

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 6

Write-Host ''
Write-Host 'Verification:'
$anchors = Get-AnchorProcesses
if ($anchors.Count -ge 1) {
    Write-Host "  anchor: running (pid $($anchors[0].ProcessId), no console window)"
} else {
    Write-Host '  anchor: NOT running' -ForegroundColor Red
}
# wsl.exe emits UTF-16; the NUL bytes between characters defeat a naive -match
$state = ((& wsl.exe --list --verbose | Out-String) -replace "`0", '')
if ($state -match "$Distro\s+Running") {
    Write-Host "  WSL: $Distro running"
} else {
    Write-Host "  WSL: $Distro not running" -ForegroundColor Red
}
Write-Host ''
Write-Host "To remove it later:  install-wsl-keepalive.ps1 -Uninstall"
