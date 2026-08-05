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
# Fix: hold one long-lived WSL session open (the anchor), and have a scheduled
# task re-create it whenever it goes missing.
#
# The task repeats rather than only firing at logon. A logon-only trigger looked
# fine until the anchor died mid-session - nothing brought it back, and the
# phone silently stopped working until the next reboot.
#
# Run WITHOUT admin - a per-user task needs no elevation.
#   powershell -ExecutionPolicy Bypass -File scripts\install-wsl-keepalive.ps1
#
# NOTE: ASCII-only on purpose. Windows PowerShell 5.1 decodes .ps1 using the
# system ANSI code page unless the file carries a UTF-8 BOM.

$ErrorActionPreference = 'Stop'

$Distro = 'Ubuntu-24.04'
$TaskName = 'Speech2agent WSL Keepalive'
$Anchor = Join-Path $PSScriptRoot 'wsl-anchor.ps1'
$CheckEvery = New-TimeSpan -Minutes 5

if (-not (Test-Path $Anchor)) { throw "Missing $Anchor" }

Write-Host '== Speech2agent WSL keepalive =='

# 1. Start it right now.
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Anchor -Distro $Distro
if ($LASTEXITCODE -eq 0) {
    Write-Host '  anchor: running'
} else {
    Write-Host '  anchor: FAILED to start' -ForegroundColor Red
}

# 2. Re-create it at logon and every few minutes thereafter.
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Anchor`" -Distro $Distro"

$atLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

# A repeating trigger needs a start time; "one minute from now" just means the
# repetition begins promptly after install.
$repeating = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval $CheckEvery

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host '  removed previous task'
}

Register-ScheduledTask -TaskName $TaskName `
    -Action $action -Trigger @($atLogon, $repeating) -Settings $settings `
    -Description 'Keeps a WSL session open so Asterisk and the Speech2agent gateway stay up.' | Out-Null

Write-Host "  task: registered (at logon, then every $($CheckEvery.TotalMinutes) min)"

# 3. Verify.
Write-Host ''
Write-Host 'Verification:'
# wsl.exe emits UTF-16, which arrives here with NUL bytes between characters -
# a naive -match 'Running' never fires. Strip them before looking.
$state = ((& wsl.exe --list --verbose | Out-String) -replace "`0", '')
if ($state -match "$Distro\s+Running") {
    Write-Host "  WSL: $Distro running"
} else {
    Write-Host "  WSL: $Distro not running" -ForegroundColor Red
}
# Count the sleep processes inside WSL, not wsl.exe on the Windows side -
# one logical anchor is two wsl.exe processes (a launcher and its child).
$sleepers = ((& wsl.exe -d $Distro -u root -- pgrep -c -f 'sleep infinity') | Out-String).Trim()
Write-Host "  anchors inside WSL: $sleepers"
Write-Host ''
Write-Host 'To stop it later:'
Write-Host "  Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
Write-Host '  wsl --shutdown'
