param(
    [ValidateSet("full_access", "safe")]
    [string]$SafetyMode = "full_access"
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$ConfigPath = Join-Path $Root "config.json"
$LogOut = Join-Path $Root "logs\server_9988.out.log"
$LogErr = Join-Path $Root "logs\server_9988.err.log"

Start-Sleep -Milliseconds 600

$conns = Get-NetTCPConnection -LocalPort 9988 -State Listen -ErrorAction SilentlyContinue
foreach ($c in $conns) {
    try {
        Stop-Process -Id $c.OwningProcess -Force -ErrorAction Stop
    } catch {}
}
Start-Sleep -Milliseconds 400

$cfg = @{
    port = 9988
    safety_mode = $SafetyMode
    workspace_dir = $env:USERPROFILE
} | ConvertTo-Json -Depth 3
[System.IO.File]::WriteAllText($ConfigPath, $cfg, [System.Text.Encoding]::UTF8)

$env:CUA_TELEMETRY = "0"
$env:DO_NOT_TRACK = "1"
$env:PYTHONPATH = $Root
Start-Process -FilePath $Python -ArgumentList "-m","app.server","--port","9988","--safety-mode",$SafetyMode -WorkingDirectory $Root -RedirectStandardOutput $LogOut -RedirectStandardError $LogErr -WindowStyle Hidden
Start-Sleep -Seconds 2
$health = Invoke-RestMethod -Uri "http://127.0.0.1:9988/health" -Method Get
Write-Host "Port 9988 active:" ($health | ConvertTo-Json -Compress) -ForegroundColor Green
