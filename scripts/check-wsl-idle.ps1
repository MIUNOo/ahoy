# Speech2agent - does vmIdleTimeout=-1 actually keep this machine's WSL alive?
#
# WSL2 reaps the whole VM about 60 seconds after the last client process
# detaches, taking systemd, Asterisk and the gateway with it. .wslconfig has
# vmIdleTimeout=-1 / instanceIdleTimeout=-1 to switch that off, but there are
# builds where it is reported to have no effect - so measure, do not assume.
#
#   powershell -ExecutionPolicy Bypass -File scripts\check-wsl-idle.ps1
#
# It blocks for -Minutes (default 6) doing nothing on purpose: touching WSL is
# what resets the idle timer, so any "helpful" progress polling would test
# nothing at all.
#
# NOTE: ASCII-only on purpose (Windows PowerShell 5.1 / ANSI code page).

param(
    [string]$Distro = 'Ubuntu-24.04',
    [int]$Minutes = 6
)

$ErrorActionPreference = 'Stop'

function Get-WslState {
    # wsl.exe emits UTF-16; the NUL bytes between characters defeat a naive -match
    ((& wsl.exe --list --verbose | Out-String) -replace "`0", '')
}

Write-Host '== WSL idle-timeout check =='
Write-Host ''

$cfg = Join-Path $env:USERPROFILE '.wslconfig'
if (Test-Path $cfg) {
    $text = Get-Content $cfg -Raw
    foreach ($k in @('vmIdleTimeout=-1', 'instanceIdleTimeout=-1')) {
        if ($text -replace '\s', '' -like "*$k*") {
            Write-Host "  .wslconfig: $k present"
        } else {
            Write-Host "  .wslconfig: $k MISSING" -ForegroundColor Yellow
        }
    }
} else {
    Write-Host "  .wslconfig: not found at $cfg" -ForegroundColor Yellow
}

# An anchor holding a session open would keep the VM up no matter what the
# config says, which would make this whole measurement meaningless.
$anchors = @(Get-CimInstance Win32_Process -Filter "Name = 'wsl.exe'" -ErrorAction SilentlyContinue |
             Where-Object { $_.CommandLine -like '*sleep infinity*' })
if ($anchors.Count -gt 0) {
    Write-Host ''
    Write-Host "  $($anchors.Count) keepalive anchor(s) running - they would keep WSL up" -ForegroundColor Yellow
    Write-Host '  regardless of the config, so this test cannot tell you anything.'
    Write-Host '  Run install-wsl-keepalive.ps1 -Uninstall first, then try again.'
    exit 2
}

Write-Host ''
Write-Host '  Starting WSL once, then leaving it completely alone.'
& wsl.exe -d $Distro -u root --exec /bin/true | Out-Null
if ((Get-WslState) -notmatch "$Distro\s+Running") {
    Write-Host "  Could not start $Distro" -ForegroundColor Red
    exit 1
}

Write-Host "  Waiting $Minutes minute(s) without touching it..."
Start-Sleep -Seconds ($Minutes * 60)

Write-Host ''
$state = Get-WslState
if ($state -match "$Distro\s+Running") {
    # Uptime is the real evidence: still Running but with uptime near zero
    # would mean it died and something restarted it.
    $uptime = ((& wsl.exe -d $Distro -u root --exec /bin/cat /proc/uptime) -join '').Split(' ')[0]
    $mins = [int]([double]$uptime / 60)
    Write-Host "  RESULT: still running, up $mins minute(s)." -ForegroundColor Green
    if ($mins -ge $Minutes) {
        Write-Host '  vmIdleTimeout=-1 works here. You do NOT need the keepalive task.'
    } else {
        Write-Host '  It restarted during the wait - install the keepalive.' -ForegroundColor Yellow
    }
} else {
    Write-Host '  RESULT: WSL shut itself down.' -ForegroundColor Yellow
    Write-Host '  vmIdleTimeout is not honoured on this build. Install the fallback:'
    Write-Host '    powershell -ExecutionPolicy Bypass -File scripts\install-wsl-keepalive.ps1'
}
