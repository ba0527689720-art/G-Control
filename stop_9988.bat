@echo off
echo Stopping cua-control-server on port 9988...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$conns = Get-NetTCPConnection -LocalPort 9988 -State Listen -ErrorAction SilentlyContinue; if (-not $conns) { Write-Host 'No server is currently listening on port 9988.' -ForegroundColor Yellow } else { foreach ($c in $conns) { Write-Host ('Stopping PID ' + $c.OwningProcess + '...') -ForegroundColor Cyan; & taskkill /F /T /PID $c.OwningProcess | Out-Null }; Write-Host 'cua-control-server stopped.' -ForegroundColor Green }"
timeout /t 2 >nul
