# Speech2agent - open SIP/RTP inbound, restricted to the Tailscale interface.
#
# Run from an ELEVATED PowerShell:
#   powershell -ExecutionPolicy Bypass -File F:\git_project\Speech2agent\scripts\setup-firewall.ps1
#
# Binding the rules to the Tailscale adapter only means the LAN and the public
# internet cannot reach these ports, while the phone can still dial in from
# cellular data.
#
# NOTE: this file is deliberately ASCII-only. Windows PowerShell 5.1 decodes
# .ps1 files using the system ANSI code page unless they carry a UTF-8 BOM,
# so non-ASCII text here would be mangled into a parse error.

#Requires -RunAsAdministrator

$ErrorActionPreference = 'Stop'

$SipPort  = '5060'
$RtpRange = '10000-10100'

$adapter = Get-NetAdapter |
    Where-Object { $_.InterfaceAlias -like '*Tailscale*' -and $_.Status -eq 'Up' } |
    Select-Object -First 1

if (-not $adapter) {
    Write-Error 'No active Tailscale adapter found. Start Tailscale first, then re-run.'
}

$alias = $adapter.InterfaceAlias
Write-Host "Using interface: $alias"

$rules = @(
    @{ Name = 'Speech2agent SIP (Tailscale)'; Port = $SipPort  },
    @{ Name = 'Speech2agent RTP (Tailscale)'; Port = $RtpRange }
)

foreach ($rule in $rules) {
    if (Get-NetFirewallRule -DisplayName $rule.Name -ErrorAction SilentlyContinue) {
        Remove-NetFirewallRule -DisplayName $rule.Name
        Write-Host "Removed stale rule: $($rule.Name)"
    }
    New-NetFirewallRule `
        -DisplayName $rule.Name `
        -Direction Inbound `
        -Action Allow `
        -Protocol UDP `
        -LocalPort $rule.Port `
        -InterfaceAlias $alias `
        -Profile Any | Out-Null
    Write-Host "Added: $($rule.Name)  UDP/$($rule.Port)"
}

# With WSL in mirrored networking mode, inbound traffic also traverses the
# Hyper-V firewall. Allow it so the rules above actually take effect.
try {
    $vm = Get-NetFirewallHyperVVMSetting -PolicyStore ActiveStore -ErrorAction Stop |
          Select-Object -First 1
    Set-NetFirewallHyperVVMSetting -Name $vm.Name -DefaultInboundAction Allow -ErrorAction Stop
    Write-Host 'Hyper-V firewall: inbound allowed for WSL.'
} catch {
    Write-Host "Hyper-V firewall step skipped: $($_.Exception.Message)"
}

Write-Host ''
Write-Host 'Done. Tailscale IP of this machine:'
Get-NetIPAddress -InterfaceAlias $alias -AddressFamily IPv4 |
    ForEach-Object { Write-Host "  $($_.IPAddress)" }
Write-Host ''
Write-Host 'Phone setup: install Tailscale (same account) + Zoiper, then create a'
Write-Host 'SIP account using the IP above and the credentials from .env'
Write-Host '(SIP_USER_EXT / SIP_USER_PASSWORD).'
