@echo off
setlocal
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ensure_env.ps1"
if %errorlevel% neq 0 (
  echo.
  echo [ERROR] Environment check or setup failed.
  pause
  exit /b %errorlevel%
)

echo Starting cua-control-server in background on port 9988...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0switch_to_9988.ps1" -SafetyMode full_access
if %errorlevel% neq 0 (
  echo.
  echo [ERROR] Failed to start cua-control-server.
  pause
  exit /b %errorlevel%
)
timeout /t 2 >nul
