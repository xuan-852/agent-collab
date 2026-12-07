param(
    [switch]$NoBrowser,
    [switch]$ServerOnly,
    [switch]$HudOnly,
    [switch]$RestartHud
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$env:PYTHONPATH = $root
$env:PATH = "$root\bin;$env:PATH"

$pythonw = (Get-Command pythonw -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $pythonw) {
    $pythonw = (Get-Command python -ErrorAction Stop | Select-Object -First 1).Source
}

function Test-HubListening {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect("127.0.0.1", 8780, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(400, $false)
        if ($ok -and $client.Connected) {
            $client.EndConnect($iar)
            $client.Close()
            return $true
        }
        $client.Close()
    } catch {}
    return $false
}

if (-not $HudOnly) {
    if (-not (Test-HubListening)) {
        Write-Host "Starting Collab Hub Server on http://127.0.0.1:8780 ..."
        Start-Process -FilePath $pythonw -ArgumentList "-m", "hub.server", "--host", "127.0.0.1", "--port", "8780" -WorkingDirectory $root -WindowStyle Hidden
        for ($i = 0; $i -lt 15; $i++) {
            if (Test-HubListening) { break }
            Start-Sleep -Milliseconds 300
        }
    } else {
        Write-Host "Collab Hub Server already running on http://127.0.0.1:8780."
    }
    if (-not $NoBrowser) {
        Start-Process "http://127.0.0.1:8780"
    }
}

if (-not $ServerOnly) {
    if ($HudOnly -or $RestartHud) {
        Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -match 'hub\.hud' } |
            ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        Get-Process -Name "AgentCollabHud" -ErrorAction SilentlyContinue |
            Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 200
    }

    $wpfHud = Join-Path $root "bin\AgentCollabHud.exe"
    if (Test-Path $wpfHud) {
        Write-Host "Starting Acrylic Desktop HUD..."
        Start-Process -FilePath $wpfHud -ArgumentList "--url", "http://127.0.0.1:8780" -WorkingDirectory $root
    } else {
        Write-Host "Starting Python Desktop HUD..."
        Start-Process -FilePath $pythonw -ArgumentList "-m", "hub.hud", "--url", "http://127.0.0.1:8780" -WorkingDirectory $root
    }
}
