$ErrorActionPreference = "Stop"
$fw = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
$wpf = "$fw\WPF"
$csc = "$fw\csc.exe"
$src = Join-Path $PSScriptRoot "AgentCollabHud.cs"
$bin = Join-Path (Split-Path (Split-Path $PSScriptRoot)) "bin"
New-Item -ItemType Directory -Force -Path $bin | Out-Null
$out = Join-Path $bin "AgentCollabHud.exe"

& $csc /nologo /target:winexe /optimize+ /out:$out `
    /r:"$wpf\PresentationFramework.dll" `
    /r:"$wpf\PresentationCore.dll" `
    /r:"$wpf\WindowsBase.dll" `
    /r:"$fw\System.Xaml.dll" `
    /r:"$fw\System.Windows.Forms.dll" `
    /r:"$fw\System.Drawing.dll" `
    /r:"$fw\System.Net.Http.dll" `
    /r:"$fw\System.Web.Extensions.dll" `
    $src

if ($LASTEXITCODE -ne 0) { throw "csc compilation failed" }
Write-Output "Built: $out"
$proc = Start-Process -FilePath $out -ArgumentList "--smoke" -Wait -PassThru
Write-Output "Smoke check exit code: $($proc.ExitCode)"
if ($proc.ExitCode -ne 0) { throw "Smoke check failed" }
