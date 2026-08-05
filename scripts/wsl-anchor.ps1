# Speech2agent - make sure the WSL keepalive anchor is running.
#
# Idempotent by design: it is meant to be run repeatedly by a scheduled task.
# If the anchor is already there it does nothing; if it is gone it starts a
# new one.
#
# Why an anchor at all: WSL2 shuts the whole VM down once no client process is
# attached, taking systemd, Asterisk and the voice gateway with it. The symptom
# is maddening - the phone works right after you touch the machine and stops
# working a minute later, and the gateway log shows it "cleanly exiting" every
# 20 seconds when in fact the VM under it disappeared.
#
# NOTE: ASCII-only on purpose. Windows PowerShell 5.1 decodes .ps1 using the
# system ANSI code page unless the file carries a UTF-8 BOM.

param([string]$Distro = 'Ubuntu-24.04')

$ErrorActionPreference = 'Stop'

$anchorArgs = "-d $Distro -u root --exec /bin/sleep infinity"

function Get-Anchors {
    # One logical anchor shows up as TWO wsl.exe processes - a launcher and the
    # child it relays for. Counting raw processes therefore always reports
    # double, and "trimming duplicates" would kill half of a perfectly healthy
    # anchor. Keep only the top-level ones (parent is not itself wsl.exe).
    $all = @(Get-CimInstance Win32_Process -Filter "Name = 'wsl.exe'" -ErrorAction SilentlyContinue |
             Where-Object { $_.CommandLine -like '*sleep infinity*' })
    $ids = @($all | ForEach-Object { $_.ProcessId })
    return @($all | Where-Object { $ids -notcontains $_.ParentProcessId })
}

$running = @(Get-Anchors)

if ($running.Count -gt 0) {
    # A check-then-start pattern on a timer can race with itself. Extras are
    # harmless (they only sleep) but would pile up over days, so trim to one.
    if ($running.Count -gt 1) {
        $running | Select-Object -Skip 1 | ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
    exit 0
}

Start-Process -FilePath 'wsl.exe' -ArgumentList $anchorArgs -WindowStyle Hidden
Start-Sleep -Seconds 3

if (@(Get-Anchors).Count -eq 0) {
    exit 1
}
exit 0
