# Speech2agent - the on/off switch.
#
#   .\phone.ps1 on       start everything and point it at the current directory
#   .\phone.ps1 off      stop the gateway and task-server
#   .\phone.ps1 status    what is running, and which project is active
#
# Run it from whatever project you want the agent to work on. Everything is
# started detached, so it keeps running after this shell (or the Claude Code
# session that invoked it) goes away.
#
# NOTE: ASCII-only on purpose. Windows PowerShell 5.1 decodes .ps1 with the
# system ANSI code page unless the file carries a UTF-8 BOM, so non-ASCII text
# here turns into a parse error.

param(
    [Parameter(Position = 0)]
    [ValidateSet('on', 'off', 'status', 'restart')]
    [string]$Action = 'status',

    # Which project the agent should work on. Defaults to the current directory.
    [string]$Project = $null
)

$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Distro = 'Ubuntu-24.04'
$Base = 'http://127.0.0.1:8091'
$TaskLog = Join-Path $env:TEMP 'speech2agent-task-server.log'

function To-WslPath([string]$WindowsPath) {
    $full = (Resolve-Path $WindowsPath).Path
    $drive = $full.Substring(0, 1).ToLower()
    return '/mnt/' + $drive + $full.Substring(2).Replace('\', '/')
}

function Wsl([string[]]$Arguments) {
    # No 2>&1: PowerShell 5.1 wraps a native exe's stderr lines in ErrorRecords
    # (NativeCommandError), which aborts the script under 'Stop' even on exit 0.
    # systemctl and friends write normal notices to stderr.
    & wsl.exe -d $Distro -u root -- @Arguments
}

function Get-Health {
    try {
        return Invoke-RestMethod -Uri "$Base/health" -TimeoutSec 3
    } catch {
        return $null
    }
}

function Test-TaskServer { return $null -ne (Get-Health) }

function Start-TaskServer {
    if (Test-TaskServer) {
        Write-Host '  task-server: already running'
        return
    }
    # pythonw, not python: a console process dies with 0xC000013A when the
    # logon session goes away, which is how the task-server kept vanishing.
    # It finds its packages through the .pth file link-packages.ps1 installs.
    $python = Join-Path $RepoRoot '.venv\Scripts\pythonw.exe'
    if (-not (Test-Path $python)) {
        throw "Missing $python - create the venv first (see README)."
    }
    Start-Process -FilePath $python -ArgumentList '-m', 'task_server' `
        -WorkingDirectory $RepoRoot -WindowStyle Hidden `
        -RedirectStandardOutput $TaskLog -RedirectStandardError "$TaskLog.err"

    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-TaskServer) {
            Write-Host '  task-server: started'
            return
        }
    }
    Write-Host "  task-server: FAILED to start, see $TaskLog.err" -ForegroundColor Red
    if (Test-Path "$TaskLog.err") { Get-Content "$TaskLog.err" -Tail 15 }
    throw 'task-server did not come up'
}

function Stop-TaskServer {
    $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
             Where-Object { $_.CommandLine -like '*task_server*' }
    if ($procs) {
        $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
        Write-Host '  task-server: stopped'
    } else {
        Write-Host '  task-server: was not running'
    }
}

function Invoke-GatewayCtl([string]$Command) {
    $script = (To-WslPath $RepoRoot) + '/scripts/gatewayctl.sh'
    Wsl @('bash', $script, $Command) | ForEach-Object { "  gateway: $_" }
}

function Assert-Asterisk {
    $state = (Wsl @('systemctl', 'is-active', 'asterisk')) -join ''
    if ($state.Trim() -ne 'active') {
        Write-Host '  asterisk: not running, starting it'
        Wsl @('systemctl', 'start', 'asterisk') | Out-Null
        Start-Sleep -Seconds 2
    } else {
        Write-Host '  asterisk: active'
    }
}

function Set-Project([string]$Path) {
    $resolved = (Resolve-Path $Path).Path
    $body = @{ path = $resolved } | ConvertTo-Json -Compress
    try {
        $reply = Invoke-RestMethod -Uri "$Base/project" -Method Post `
            -Body $body -ContentType 'application/json; charset=utf-8'
        Write-Host "  project: $resolved"
        return $true
    } catch {
        $detail = $_.ErrorDetails.Message
        Write-Host "  project: REFUSED - $resolved" -ForegroundColor Yellow
        if ($detail) { Write-Host "           $detail" -ForegroundColor Yellow }
        Write-Host '           Add it to ALLOWED_DIRS in .env if you want the agent to work there.'
        return $false
    }
}

function Show-Registration {
    $out = (Wsl @('asterisk', '-rx', 'pjsip show contacts')) -join "`n"
    if ($out -match 'Avail') {
        Write-Host '  phone: registered' -ForegroundColor Green
    } else {
        Write-Host '  phone: NOT registered - open the softphone on your handset' -ForegroundColor Yellow
    }
}

function Show-Status {
    Write-Host 'Speech2agent status'
    Assert-Asterisk
    Invoke-GatewayCtl 'status'
    $health = Get-Health
    if ($health) {
        $proj = if ($health.project) { $health.project } else { '(not set, using ALLOWED_DIRS default)' }
        Write-Host '  task-server: running'
        Write-Host "  project: $proj"
        Write-Host "  active tasks: $($health.active)"
    } else {
        Write-Host '  task-server: not running'
    }
    Show-Registration
}

switch ($Action) {
    'on' {
        Write-Host 'Speech2agent: bringing the phone online'
        $target = if ($Project) { $Project } else { (Get-Location).Path }
        Assert-Asterisk
        Start-TaskServer
        Invoke-GatewayCtl 'start'
        Set-Project $target | Out-Null
        Show-Registration
        Write-Host ''
        Write-Host 'Ready. Dial 1001 and say what you want done.'
    }
    'off' {
        Write-Host 'Speech2agent: taking the phone offline'
        Invoke-GatewayCtl 'stop'
        Stop-TaskServer
        Write-Host 'Asterisk left running (it is a systemd service).'
    }
    'restart' {
        Write-Host 'Speech2agent: restarting'
        Invoke-GatewayCtl 'stop'
        Stop-TaskServer
        Start-Sleep -Seconds 2
        $target = if ($Project) { $Project } else { (Get-Location).Path }
        Assert-Asterisk
        Start-TaskServer
        Invoke-GatewayCtl 'start'
        Set-Project $target | Out-Null
        Show-Registration
    }
    default { Show-Status }
}
