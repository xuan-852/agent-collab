param(
    [string]$Path = (Get-Location).Path
)

$ErrorActionPreference = "Stop"
$resolved = (Resolve-Path -LiteralPath $Path).Path
& (Join-Path $PSScriptRoot "start-collab.ps1") -NoBrowser
$encoded = [Uri]::EscapeDataString($resolved)
Start-Process "http://127.0.0.1:8780/?project=$encoded"
