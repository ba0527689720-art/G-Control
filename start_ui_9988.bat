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



if exist ".venv\Scripts\pythonw.exe" (

  start "" ".venv\Scripts\pythonw.exe" -m app.desktop --port 9988 --replace

) else (

  start "" ".venv\Scripts\python.exe" -m app.desktop --port 9988 --replace

)

exit /b 0

