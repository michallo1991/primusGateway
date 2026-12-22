<#
.SYNOPSIS
Install Primus Gateway into a local virtual environment and check the setup.

.DESCRIPTION
Creates .venv next to this script unless -NoVenv is used, installs the
package in editable mode with the selected optional extras, and runs the
read-only installation diagnostics.

.PARAMETER Extras
minimal (standard library only), docs (Google transports), auth (OS keyring),
or all (both). Default: all.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File .\install.ps1
#>
[CmdletBinding()]
param(
    [ValidateSet("minimal", "docs", "auth", "all")]
    [string]$Extras = "all",
    [string]$Python = "python",
    [switch]$NoVenv
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$spec = if ($Extras -eq "minimal") { "." } else { ".[$Extras]" }

if ($NoVenv) {
    $pyExe = $Python
    & $pyExe -m pip install -e $spec
    if ($LASTEXITCODE -ne 0) { throw "Installation failed." }
} else {
    $venv = Join-Path $PSScriptRoot ".venv"
    $pyExe = Join-Path $venv "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $pyExe)) {
        & $Python -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw "Could not create the virtual environment." }
    }
    & $pyExe -m pip install -e $spec
    if ($LASTEXITCODE -ne 0) { throw "Installation failed." }
}

& $pyExe -m primus_gateway --diagnose
if ($LASTEXITCODE -ne 0) { throw "Installation diagnostics failed." }

$launcher = if ($NoVenv) {
    "$Python"
} else {
    ".\.venv\Scripts\python.exe"
}
Write-Host ""
Write-Host "Primus Gateway is installed."
Write-Host "Next:"
Write-Host "  $launcher -m primus_gateway --help"
Write-Host "  $launcher -m primus_gateway --list-tools --repo C:\path\to\repo --allow README.md"
Write-Host "  $launcher -m primus_gateway.tokens create --output C:\Private\tokens.json --scopes read"
Write-Host "  $launcher -m primus_gateway.desktop   # optional desktop panel (needs Tk)"
Write-Host "See INSTALL.md for Google transports, REST/MCP setup and security notes."
