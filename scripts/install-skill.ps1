# Speech2agent - install the skill into Claude Code.
#
#   powershell -ExecutionPolicy Bypass -File scripts\install-skill.ps1
#
# Installs to the USER-level skill directory so it works from any project -
# the whole point is to cd into some repo, start Claude Code, and say
# "connect the phone".
#
# Uses a directory junction rather than a copy, so the repo stays the single
# source of truth and edits to SKILL.md take effect immediately. Junctions do
# not need admin rights on Windows (symlinks do, unless Developer Mode is on).
#
# NOTE: ASCII-only on purpose. Windows PowerShell 5.1 decodes .ps1 with the
# system ANSI code page unless the file carries a UTF-8 BOM.

param(
    # Install into this repo's .claude/skills instead of the user-level one.
    [switch]$ProjectOnly,
    # Copy the files instead of linking (use if junctions are unavailable).
    [switch]$Copy
)

$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Source = Join-Path $RepoRoot 'skill\speech2agent'
$Name = 'speech2agent'

if (-not (Test-Path (Join-Path $Source 'SKILL.md'))) {
    throw "Missing $Source\SKILL.md"
}

$TargetRoot = if ($ProjectOnly) {
    Join-Path $RepoRoot '.claude\skills'
} else {
    Join-Path $env:USERPROFILE '.claude\skills'
}
$Target = Join-Path $TargetRoot $Name

New-Item -ItemType Directory -Force -Path $TargetRoot | Out-Null

if (Test-Path $Target) {
    $item = Get-Item $Target -Force
    if ($item.LinkType) {
        Write-Host "Removing existing $($item.LinkType): $Target"
        # Remove-Item on a junction deletes the link, not the target - but be
        # explicit about it so a future reader does not have to wonder.
        [IO.Directory]::Delete($Target)
    } else {
        Write-Host "Removing existing directory: $Target"
        Remove-Item -Recurse -Force $Target
    }
}

if ($Copy) {
    Copy-Item -Recurse $Source $Target
    Write-Host "Copied: $Target"
    Write-Host 'Note: edits to the repo will NOT propagate. Re-run to refresh.'
} else {
    try {
        New-Item -ItemType Junction -Path $Target -Target $Source | Out-Null
        Write-Host "Linked: $Target -> $Source"
    } catch {
        Write-Host 'Junction failed, falling back to a copy.' -ForegroundColor Yellow
        Copy-Item -Recurse $Source $Target
        Write-Host "Copied: $Target"
    }
}

Write-Host ''
Write-Host 'Verifying:'
$skillFile = Join-Path $Target 'SKILL.md'
if (Test-Path $skillFile) {
    $head = (Get-Content $skillFile -TotalCount 4) -join ' | '
    Write-Host "  SKILL.md readable"
    Write-Host "  $head"
} else {
    throw "SKILL.md not reachable at $skillFile"
}

Write-Host ''
Write-Host 'Restart Claude Code (or start a new session) to pick it up.'
Write-Host 'Then, from any project directory, say: connect the phone'
