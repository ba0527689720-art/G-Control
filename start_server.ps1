param(
    [int]$Port = 9989,
    [ValidateSet("full_access", "safe")]
    [string]$SafetyMode = "full_access"
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$env:CUA_TELEMETRY = "0"
$env:DO_NOT_TRACK = "1"
$env:PYTHONPATH = $Root

Write-Host "Starting cua-control-server on http://127.0.0.1:$Port (mode=$SafetyMode)..." -ForegroundColor Cyan
& $Python -m app.server --port $Port --safety-mode $SafetyMode
