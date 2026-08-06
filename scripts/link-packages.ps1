# Speech2agent - make both packages importable from the venv without PYTHONPATH.
#
#   powershell -ExecutionPolicy Bypass -File scripts\link-packages.ps1
#
# Drops a .pth file into the venv's site-packages listing both src directories.
# Python reads .pth files at startup and appends those paths to sys.path.
#
# Why this matters beyond tidiness: without it the task-server has to be started
# through a .cmd wrapper that sets PYTHONPATH, and that wrapper opens a console.
# When the logon session goes away the console gets a close event and Python
# dies with 0xC000013A (STATUS_CONTROL_C_EXIT) - which is exactly how the
# task-server kept disappearing. No PYTHONPATH means we can launch pythonw.exe
# directly, and pythonw has no console to be killed through.
#
# NOTE: ASCII-only on purpose (Windows PowerShell 5.1 / ANSI code page).

$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$SitePackages = Join-Path $RepoRoot '.venv\Lib\site-packages'

if (-not (Test-Path $SitePackages)) {
    throw "Missing $SitePackages - create the venv first."
}

$paths = @(
    (Join-Path $RepoRoot 'voice_gateway\src'),
    (Join-Path $RepoRoot 'task_server\src')
)
foreach ($p in $paths) {
    if (-not (Test-Path $p)) { throw "Missing $p" }
}

$pth = Join-Path $SitePackages 'speech2agent.pth'
Set-Content -Path $pth -Value $paths -Encoding ASCII
Write-Host "Wrote $pth"
$paths | ForEach-Object { Write-Host "  $_" }

Write-Host ''
Write-Host 'Verifying import without PYTHONPATH:'
$python = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$env:PYTHONPATH = ''
& $python -c "import task_server, voice_gateway; print('  ok:', task_server.__name__, voice_gateway.__name__)"
if ($LASTEXITCODE -ne 0) { throw 'Import check failed.' }
