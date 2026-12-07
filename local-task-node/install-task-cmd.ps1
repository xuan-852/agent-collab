<#
.SYNOPSIS
  在 Windows 上为本机任务节点安装全局短命令 `task`（零第三方依赖）。
#>
$ErrorActionPreference = "Stop"

$srcDir = Join-Path $PSScriptRoot "src"
$py = (Get-Command python -ErrorAction Stop | Select-Object -First 1).Source

# 优先选择已在 PATH 中的用户可写目录
$candidates = @(
    (Join-Path $env:USERPROFILE "scoop\shims"),
    (Join-Path $env:USERPROFILE ".local\bin"),
    (Split-Path -Parent $py)
)
$pathEntries = ($env:PATH -split ";") | Where-Object { $_ } | ForEach-Object { $_.TrimEnd("\") }
$targetDir = $null
foreach ($dir in $candidates) {
    if ((Test-Path $dir) -and ($pathEntries -contains $dir.TrimEnd("\"))) {
        $targetDir = $dir
        break
    }
}
if (-not $targetDir) {
    $targetDir = Join-Path $env:USERPROFILE ".local\bin"
    New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
    Write-Host "提示：已安装到 $targetDir，请确保该目录已加入用户 PATH。" -ForegroundColor Yellow
}

$shimPath = Join-Path $targetDir "task.cmd"
$content = @"
@echo off
setlocal
set "PYTHONPATH=$srcDir;%PYTHONPATH%"
"$py" -m tasknode.cli %*
endlocal
"@
Set-Content -Path $shimPath -Value $content -Encoding ASCII
Write-Host "已安装全局命令: $shimPath" -ForegroundColor Green
Write-Host "试试看: task demo  或  task watch"
