# SPDX-License-Identifier: AGPL-3.0-only
# Build the Windows installer: a relocatable Python with both services, their dependencies and the
# launcher, packed by Inno Setup into one per-user Setup program.
#
#   pwsh -File windows/build-installer.ps1 -Iscc "C:\path\to\ISCC.exe" [-Python python] [-OutDir build\windows-installer]
#
# Output (in -OutDir):
#   Ahoy-Setup-<version>-<commit count>-<short commit>.exe   the installer (unsigned)
#   manifest.txt                                             exact versions of everything inside
#   SHA256SUMS.txt                                           sha256 of the installer
#
# How it mirrors the macOS bundle (scripts/build-python-bundle.sh):
# - The interpreter is python-build-standalone "install_only_stripped", the same release and Python
#   version as on macOS, pinned by URL and sha256 below.
# - Nothing is resolved at build time. Every package comes from windows/requirements-win64.txt with
#   its hash (pip --require-hashes --no-deps); the build backend for our own wheels comes from
#   windows/build-requirements.txt the same way.
# - The version is VERSION at the repository root, the build number is the commit count.
# - Claude Code is not included. The claude-agent-sdk wheel for Windows carries Anthropic's
#   claude.exe (claude_agent_sdk\_bundled, about 380 MB); it is removed from the staged files, as
#   on macOS, and windows/scan-bundle.py fails the build if any of it is left. The user installs
#   and signs in to their own Claude Code; the task service always starts that one by its path.
#
# -Python is only used to build our three wheels (it never ends up in the installer).
param(
    [Parameter(Mandatory = $true)][string]$Iscc,
    [string]$Python = "python",
    [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$repo = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $repo "build\windows-installer" }

# python-build-standalone 20261110, CPython 3.12.16, x86_64-pc-windows-msvc, install_only_stripped.
# The sha256 is the digest GitHub shows for the release file.
$PbsUrl = "https://github.com/astral-sh/python-build-standalone/releases/download/20261110/cpython-3.12.16%2B20261110-x86_64-pc-windows-msvc-install_only_stripped.tar.gz"
$PbsSha256 = "355ee61b8207b91574491b1c6dc9b0ebb4408fc56bfafe498f3ef439314b52dc"

$started = Get-Date
function Step([string]$name) { Write-Host ""; Write-Host "==> $name  (+$([int]((Get-Date) - $started).TotalSeconds)s)" }
function Run([string]$exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) { throw "$exe $($arguments -join ' ') failed with exit code $LASTEXITCODE" }
}

# ── version ───────────────────────────────────────────
$version = (Get-Content (Join-Path $repo "VERSION") -Raw).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw "VERSION is not X.Y.Z: '$version'" }
$build = (& git -C $repo rev-list --count HEAD).Trim()
$commit = (& git -C $repo rev-parse --short=7 HEAD).Trim()
if ($build -notmatch '^\d+$' -or $commit -notmatch '^[0-9a-f]{7,}$') { throw "cannot read the commit count / hash (is this a full clone?)" }
if ([int]$build -lt 50) { throw "commit count is ${build}; this looks like a shallow clone (use fetch-depth: 0)" }
$name = "Ahoy-Setup-$version-$build-$commit"
Write-Host "Building $name"

$work = Join-Path $OutDir "work"
$stage = Join-Path $OutDir "stage"
foreach ($dir in @($work, $stage)) { if (Test-Path $dir) { Remove-Item -Recurse -Force $dir } }
New-Item -ItemType Directory -Force -Path $work, $stage | Out-Null
Get-ChildItem $OutDir -Filter "Ahoy-Setup-*.exe" -ErrorAction SilentlyContinue | Remove-Item -Force

# ── the interpreter ───────────────────────────────────
Step "Download Python (pinned, sha256 checked)"
$archive = Join-Path $work "python.tar.gz"
Invoke-WebRequest -Uri $PbsUrl -OutFile $archive
$got = (Get-FileHash -Algorithm SHA256 $archive).Hash.ToLowerInvariant()
if ($got -ne $PbsSha256) { throw "sha256 mismatch for the Python archive: expected $PbsSha256, got $got" }
# Windows' own tar (bsdtar). Git's tar would read "C:\..." as a remote host.
Run (Join-Path $env:SystemRoot "System32\tar.exe") @("-xzf", $archive, "-C", $stage)
$py = Join-Path $stage "python\python.exe"
if (-not (Test-Path $py)) { throw "the archive did not contain python\python.exe" }
# The Start Menu entry "Ahoy" runs pythonw.exe (no console window).
if (-not (Test-Path (Join-Path $stage "python\pythonw.exe"))) { throw "the archive did not contain python\pythonw.exe" }
$pyVersion = (& $py -I -c "import sys; print(sys.version.split()[0])").Trim()
Write-Host "Bundled Python $pyVersion"

# ── our own wheels ────────────────────────────────────
Step "Build the wheels of voice_gateway, task_server and the launcher"
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
$env:PIP_NO_INPUT = "1"
$buildEnv = Join-Path $work "buildenv"
Run $Python @("-m", "venv", $buildEnv)
$buildPy = Join-Path $buildEnv "Scripts\python.exe"
Run $buildPy @("-m", "pip", "install", "--quiet", "--no-deps", "--require-hashes", "--only-binary", ":all:",
    "-r", (Join-Path $repo "windows\build-requirements.txt"))
$wheels = Join-Path $work "wheels"
Run $buildPy @("-m", "pip", "wheel", "--quiet", "--no-deps", "--no-build-isolation", "-w", $wheels,
    (Join-Path $repo "voice_gateway"), (Join-Path $repo "task_server"), (Join-Path $repo "windows\launcher"))
$ownWheels = @(Get-ChildItem $wheels -Filter "*.whl")
if ($ownWheels.Count -ne 3) { throw "expected 3 wheels, got $($ownWheels.Count)" }
$ownWheels | ForEach-Object { Write-Host "  $($_.Name)" }

# ── packages into the bundled interpreter ─────────────
Step "Install the pinned runtime packages (hashes required, nothing resolved)"
Run $py @("-I", "-m", "pip", "install", "--quiet", "--no-deps", "--require-hashes", "--only-binary", ":all:",
    "--no-warn-script-location", "--no-compile", "-r", (Join-Path $repo "windows\requirements-win64.txt"))
Run $py (@("-I", "-m", "pip", "install", "--quiet", "--no-deps", "--no-index", "--no-warn-script-location", "--no-compile") +
    @($ownWheels | ForEach-Object { $_.FullName }))

Step "Resolved versions"
$frozen = (& $py -I -m pip list --format=freeze) | Where-Object { $_ -notmatch '^pip==' }
if ($LASTEXITCODE -ne 0) { throw "pip list failed" }
$frozen | ForEach-Object { Write-Host "  $_" }
foreach ($needed in @("voice-gateway==$version", "task-server==$version", "ahoy-launcher==$version")) {
    if (($frozen -replace '_', '-') -notcontains $needed) { throw "the bundle does not contain $needed" }
}

# What the build was made from, for the launcher's banner and the services' /health.
$site = Join-Path $stage "python\Lib\site-packages"
@{ version = $version; build = $build; commit = $commit } | ConvertTo-Json -Compress |
    Set-Content -Path (Join-Path $site "ahoy_launcher\build.json") -Encoding ascii -NoNewline

# Anthropic's Claude Code inside the claude-agent-sdk wheel (claude.exe and its version file):
# proprietary, not ours to redistribute, and never started by Ahoy. The whole folder goes.
$sdkBundled = Join-Path $site "claude_agent_sdk\_bundled"
if (Test-Path $sdkBundled) {
    $removed = (Get-ChildItem $sdkBundled -Recurse -File | Measure-Object -Property Length -Sum)
    Remove-Item -Recurse -Force $sdkBundled
    Write-Host ("Removed claude_agent_sdk\_bundled: {0} file(s), {1:N0} MB" -f $removed.Count, ($removed.Sum / 1MB))
} else {
    Write-Host "claude_agent_sdk\_bundled is not in this wheel; nothing to remove"
}
if (Test-Path $sdkBundled) { throw "could not remove $sdkBundled" }

# Not needed at run time: pip itself, and the .exe shims pip generated (they point at this machine's path).
Get-ChildItem $site -Directory | Where-Object { $_.Name -eq "pip" -or $_.Name -like "pip-*.dist-info" } |
    Remove-Item -Recurse -Force
Remove-Item -Recurse -Force (Join-Path $stage "python\Scripts") -ErrorAction SilentlyContinue
# Only for compiling C extensions against this Python.
foreach ($dir in @("python\libs", "python\include")) {
    Remove-Item -Recurse -Force (Join-Path $stage $dir) -ErrorAction SilentlyContinue
}

Step "Compile to bytecode"
# unchecked-hash: the .pyc files are used as they are, whatever the file times are after installing,
# so the first start is fast and Python does not rewrite them in the install folder.
& $py -I -m compileall -q -j 0 --invalidation-mode unchecked-hash (Join-Path $stage "python\Lib") | Out-Null
Write-Host "compileall exit code $LASTEXITCODE (some library files are not meant to compile; that is fine)"
$global:LASTEXITCODE = 0

Step "Self-check of the staged bundle"
Run $py @("-I", "-m", "ahoy_launcher", "selfcheck")

# ── documents that go with the program ────────────────
foreach ($file in @("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md", "WINDOWS.md")) {
    Copy-Item (Join-Path $repo $file) (Join-Path $stage $file)
}
Copy-Item (Join-Path $repo "windows\installer\ahoy.ico") (Join-Path $stage "ahoy.ico")
$manifest = @(
    "Ahoy for Windows $version (build $build, commit $commit)",
    "Python $pyVersion (python-build-standalone 20261110, x86_64-pc-windows-msvc, install_only_stripped)",
    "Python archive sha256 $PbsSha256",
    "Packages:"
) + ($frozen | ForEach-Object { "  $_" })
$manifest | Set-Content -Path (Join-Path $stage "manifest.txt") -Encoding utf8

Step "Scan of the staged bundle (no secrets, no Claude Code)"
Run $buildPy @((Join-Path $repo "windows\scan-bundle.py"), $stage)

$size = (Get-ChildItem $stage -Recurse -File | Measure-Object -Property Length -Sum)
Write-Host ("Staged: {0} files, {1:N0} MB" -f $size.Count, ($size.Sum / 1MB))

# ── the installer ─────────────────────────────────────
Step "Inno Setup"
if (-not (Test-Path $Iscc)) { throw "ISCC.exe not found at $Iscc" }
Run $Iscc @("/Q", "/DAppVersion=$version", "/DAppBuild=$build", "/DAppCommit=$commit", "/DStageDir=$stage",
    "/DOutputDir=$OutDir", "/DOutputName=$name", (Join-Path $repo "windows\installer\ahoy.iss"))
$installer = Join-Path $OutDir "$name.exe"
if (-not (Test-Path $installer)) { throw "Inno Setup did not produce $installer" }
$hash = (Get-FileHash -Algorithm SHA256 $installer).Hash.ToLowerInvariant()
"$hash  $name.exe" | Set-Content -Path (Join-Path $OutDir "SHA256SUMS.txt") -Encoding ascii
Copy-Item (Join-Path $stage "manifest.txt") (Join-Path $OutDir "manifest.txt") -Force

Step "Done"
Write-Host ("{0}  {1:N1} MB  sha256 {2}" -f $installer, ((Get-Item $installer).Length / 1MB), $hash)
if ($env:GITHUB_OUTPUT) {
    "installer=$installer" | Add-Content -Path $env:GITHUB_OUTPUT
    "name=$name" | Add-Content -Path $env:GITHUB_OUTPUT
}
