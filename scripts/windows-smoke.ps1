# SPDX-License-Identifier: AGPL-3.0-only
# Smoke test for Windows: start the task server and the WebSocket gateway from PowerShell
# with a throwaway configuration, check that both answer, stop them cleanly, and make sure
# nothing is left running.
#
#   pwsh -File scripts/windows-smoke.ps1 [-Python python]
#
# Everything lives in a temporary folder (its own .env, database and logs). The token in
# it is a dummy value made up here; no real configuration is read. Exit code 0 = passed.
param(
    [string]$Python = "python",
    [int]$TaskPort = 18091,
    [int]$GatewayPort = 18092,
    [int]$StartTimeoutSeconds = 90,
    [int]$StopTimeoutSeconds = 30
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$root = Join-Path ([System.IO.Path]::GetTempPath()) ("ahoy-smoke-" + [System.Guid]::NewGuid().ToString("N").Substring(0, 8))
$project = Join-Path $root "project"
New-Item -ItemType Directory -Force -Path $project | Out-Null

# A dummy token: this smoke test never uses a real one, and nothing here prints it.
$token = "smoke-" + [System.Guid]::NewGuid().ToString("N")
@"
WS_AUTH_TOKEN=$token
WS_HOST=127.0.0.1
WS_PORT=$GatewayPort
TASK_SERVER_HOST=127.0.0.1
TASK_SERVER_PORT=$TaskPort
TASK_SERVER_URL=http://127.0.0.1:$TaskPort
TASK_DB_PATH=./data/tasks.db
ALLOWED_DIRS=$project
"@ | Set-Content -Path (Join-Path $root ".env") -Encoding utf8
# The services find their configuration root through SPEECH2AGENT_ROOT.
$env:SPEECH2AGENT_ROOT = $root
$env:WS_AUTH_TOKEN = $token

$failed = $false
function Fail([string]$message) {
    Write-Host "FAIL: $message"
    $script:failed = $true
}

function Start-Service-Process([string]$module, [string]$logName) {
    # Each service gets a console of its own (hidden), so it can be asked to stop with
    # Ctrl+C later. Its output goes to a log file it opens itself (AHOY_LOG_FILE).
    $env:AHOY_LOG_FILE = Join-Path $root $logName
    try {
        return Start-Process -FilePath $Python -ArgumentList @("-m", $module) -WorkingDirectory $repo `
            -WindowStyle Hidden -PassThru
    } finally {
        Remove-Item Env:AHOY_LOG_FILE
    }
}

function Wait-Until([scriptblock]$probe, [int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try { if (& $probe) { return $true } } catch { }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Port-Listening([int]$port) {
    return [bool](Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
}

function Descendants([int[]]$parents) {
    # Every process whose parent chain leads to one of our services.
    $all = Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, Name
    $found = @()
    $frontier = $parents
    while ($frontier.Count -gt 0) {
        $next = @($all | Where-Object { $frontier -contains $_.ParentProcessId -and $found.ProcessId -notcontains $_.ProcessId })
        $found += $next
        $frontier = @($next | ForEach-Object { [int]$_.ProcessId })
    }
    return $found
}

Write-Host "Temporary configuration root: $root"
$task = $null
$gateway = $null
try {
    $task = Start-Service-Process "task_server" "task-server.log"
    $gateway = Start-Service-Process "voice_gateway.ws_server" "ws-gateway.log"
    Write-Host "Started task server (pid $($task.Id)) and gateway (pid $($gateway.Id))"

    # 1. The task server answers on its health endpoint.
    $health = $null
    $up = Wait-Until { $script:health = Invoke-RestMethod -Uri "http://127.0.0.1:$TaskPort/health" -TimeoutSec 5; $script:health.ok } $StartTimeoutSeconds
    if ($up) {
        Write-Host "task server: /health ok, version $($health.version), allowed folders: $($health.allowed_dirs)"
        if ($health.allowed_dirs -ne 1) { Fail "expected exactly one allowed folder, got $($health.allowed_dirs)" }
    } else {
        Fail "task server did not answer /health within $StartTimeoutSeconds seconds"
    }

    # 2. The management endpoints refuse a caller without the local console token.
    try {
        $denied = Invoke-WebRequest -Uri "http://127.0.0.1:$TaskPort/allowed-dirs" -TimeoutSec 5 -SkipHttpErrorCheck
        if ($denied.StatusCode -ne 403) { Fail "/allowed-dirs without the console token returned $($denied.StatusCode), expected 403" }
        else { Write-Host "task server: /allowed-dirs without the console token is refused (403)" }
    } catch { Fail "could not query /allowed-dirs: $($_.Exception.Message)" }

    # 3. The gateway listens, refuses a wrong token and accepts the right one.
    if (-not (Wait-Until { Port-Listening $GatewayPort } $StartTimeoutSeconds)) {
        Fail "gateway did not start listening on port $GatewayPort"
    } else {
        & $Python (Join-Path $repo "scripts/ws-ping.py") "ws://127.0.0.1:$GatewayPort"
        if ($LASTEXITCODE -ne 0) { Fail "gateway health check failed (exit code $LASTEXITCODE)" }
    }

    # 4. Remember the process trees, then ask both services to stop the way Ctrl+C would.
    $servicePids = @($task.Id, $gateway.Id)
    $children = @(Descendants $servicePids)
    $allPids = $servicePids + @($children | ForEach-Object { [int]$_.ProcessId })
    & $Python (Join-Path $repo "scripts/windows-ctrl-c.py") $task.Id $gateway.Id
    if ($LASTEXITCODE -ne 0) { Fail "could not send Ctrl+C to the services" }

    foreach ($entry in @(@{ Name = "task server"; Process = $task }, @{ Name = "gateway"; Process = $gateway })) {
        if ($entry.Process.WaitForExit($StopTimeoutSeconds * 1000)) {
            Write-Host "$($entry.Name): exited on its own after Ctrl+C"
        } else {
            Fail "$($entry.Name) was still running $StopTimeoutSeconds seconds after Ctrl+C"
        }
    }

    # 5. Clean shutdown really happened (the services say so in their logs)...
    $taskLog = Get-Content (Join-Path $root "task-server.log") -Raw -Encoding utf8 -ErrorAction SilentlyContinue
    $gatewayLog = Get-Content (Join-Path $root "ws-gateway.log") -Raw -Encoding utf8 -ErrorAction SilentlyContinue
    if ($taskLog -notmatch "Application shutdown complete") { Fail "task server log has no 'Application shutdown complete'" }
    if ($gatewayLog -notmatch "WS 网关已停止") { Fail "gateway log has no clean-stop line" }
    if (($taskLog + $gatewayLog) -match [regex]::Escape($token)) { Fail "the token appears in a service log" }
    if (($taskLog + $gatewayLog) -match "UnicodeEncodeError|Traceback") { Fail "a service log contains a traceback" }

    # 6. ...and nothing is left behind: no process from either tree, both ports free.
    Start-Sleep -Seconds 1
    $left = @(Get-Process -Id $allPids -ErrorAction SilentlyContinue)
    if ($left.Count -gt 0) { Fail ("orphan processes: " + (($left | ForEach-Object { "$($_.ProcessName)($($_.Id))" }) -join ", ")) }
    else { Write-Host "no orphan processes ($($allPids.Count) pids checked)" }
    foreach ($port in @($TaskPort, $GatewayPort)) {
        if (Port-Listening $port) { Fail "port $port is still listening" }
    }
} finally {
    # Whatever happened above, do not leave anything running on the machine.
    foreach ($process in @($task, $gateway)) {
        if ($process -and -not $process.HasExited) {
            & taskkill /PID $process.Id /T /F | Out-Null
        }
    }
    if ($failed) {
        foreach ($name in @("task-server.log", "ws-gateway.log")) {
            $path = Join-Path $root $name
            if (Test-Path $path) {
                Write-Host "----- last lines of $name -----"
                (Get-Content $path -Tail 40 -Encoding utf8) -replace [regex]::Escape($token), "***" | Write-Host
            } else {
                Write-Host "----- $name was never written -----"
            }
        }
    }
    Remove-Item -Recurse -Force $root -ErrorAction SilentlyContinue
}

if ($failed) { Write-Host "Smoke test FAILED"; exit 1 }
Write-Host "Smoke test passed"
exit 0
