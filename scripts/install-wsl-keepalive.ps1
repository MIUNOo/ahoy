# Speech2agent - keep the WSL VM alive so Asterisk keeps running.
#
# WSL2 shuts the whole VM down once no client process is attached, which takes
# systemd and Asterisk with it. Symptom: the SIP phone registers fine right
# after you run any wsl.exe command, then starts returning 408 a minute later.
#
# Fix: hold one long-lived WSL session open (the "anchor"), and register a
# logon-triggered scheduled task so it comes back after a reboot.
#
# Run WITHOUT admin - a per-user logon task does not need elevation.
#   powershell -ExecutionPolicy Bypass -File scripts\install-wsl-keepalive.ps1
#
# NOTE: ASCII-only on purpose. Windows PowerShell 5.1 decodes .ps1 with the
# system ANSI code page unless the file carries a UTF-8 BOM.

$ErrorActionPreference = 'Stop'

$Distro   = 'Ubuntu-24.04'
$TaskName = 'Speech2agent WSL Keepalive'
# 'sleep infinity' costs nothing and never exits, so the VM never goes idle.
$Anchor   = "-d $Distro -u root --exec /bin/sleep infinity"

function Start-Anchor {
    $running = Get-CimInstance Win32_Process -Filter "Name = 'wsl.exe'" -ErrorAction SilentlyContinue |
               Where-Object { $_.CommandLine -like '*sleep infinity*' }
    if ($running) {
        Write-Host "Anchor already running (PID $($running.ProcessId -join ', '))."
        return
    }
    Start-Process -FilePath 'wsl.exe' -ArgumentList $Anchor -WindowStyle Hidden
    Start-Sleep -Seconds 3
    Write-Host 'Anchor started.'
}

Write-Host "== Speech2agent WSL keepalive =="

# 1. Start it right now.
Start-Anchor

# 2. Make it survive a reboot.
$action  = New-ScheduledTaskAction -Execute 'wsl.exe' -Argument $Anchor
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host 'Removed previous scheduled task.'
}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description 'Holds a WSL session open so Asterisk stays up for Speech2agent.' | Out-Null

Write-Host "Scheduled task registered: $TaskName (runs at logon)"

# 3. Verify.
Start-Sleep -Seconds 2
Write-Host ''
Write-Host 'Verification:'
wsl.exe --list --verbose
Write-Host ''
Write-Host 'Asterisk status:'
wsl.exe -d $Distro -u root -- systemctl is-active asterisk
Write-Host ''
Write-Host 'Leave this alone. To stop it later:'
Write-Host "  Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
Write-Host '  Get-Process wsl | Where-Object { $_.Id } | Stop-Process   # or just: wsl --shutdown'
