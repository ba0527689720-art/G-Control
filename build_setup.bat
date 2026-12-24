@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
title Gemini Control - Build Setup Installer
set "NO_PAUSE=0"
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"

echo ====================================================================
echo   Gemini Control v2.0.3 - One-Click Clean Build ^& Installer
echo   - Auto-installs missing build prerequisites (Python, venv, deps, Inno Setup)
echo   - Cleans previous build/installer artifacts automatically
echo   - Bundles cua-driver engine + UI + dependencies
echo   - Never includes cookies, Google accounts, or personal settings
echo ====================================================================
echo.

set "VENV_PY=.venv\Scripts\python.exe"
set "VENV_PYI=.venv\Scripts\pyinstaller.exe"

echo [0/5] Checking and auto-installing required build tools...
if not exist "%VENV_PY%" (
  call :ensure_venv
  if errorlevel 1 (
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
  )
)

echo [INFO] Ensuring pip and required Python packages from requirements.txt ...
"%VENV_PY%" -m pip install --no-input --quiet --upgrade pip >nul 2>&1
if exist "requirements.txt" (
  "%VENV_PY%" -m pip install --no-input --upgrade-strategy only-if-needed -r requirements.txt
  if errorlevel 1 (
    echo [ERROR] Failed to install required Python dependencies from requirements.txt.
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
  )
)

if not exist "%VENV_PYI%" (
  echo [INFO] Installing PyInstaller inside .venv ...
  "%VENV_PY%" -m pip install --no-input --upgrade-strategy only-if-needed pyinstaller
  if errorlevel 1 (
    echo [ERROR] Failed to install PyInstaller inside .venv.
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
  )
)

call :find_iscc
if not defined ISCC_EXE (
  echo [INFO] Inno Setup 6 ^(ISCC.exe^) not found. Installing automatically...
  where winget >nul 2>&1 && (
    winget install --id JRSoftware.InnoSetup -e --silent --accept-package-agreements --accept-source-agreements
  )
  call :find_iscc
)
if not defined ISCC_EXE (
  echo [INFO] Trying direct download of official Inno Setup 6 installer...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $tmp=Join-Path $env:TEMP 'innosetup-install.exe'; Invoke-WebRequest -Uri 'https://jrsoftware.org/download.php/is.exe' -OutFile $tmp -UseBasicParsing; Start-Process -FilePath $tmp -ArgumentList '/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/CURRENTUSER' -Wait; Remove-Item -Force -ErrorAction SilentlyContinue $tmp"
  call :find_iscc
)
if not defined ISCC_EXE (
  echo [ERROR] Inno Setup 6 could not be installed automatically. Install from https://jrsoftware.org/isdl.php
  if "%NO_PAUSE%"=="0" pause
  exit /b 2
)
echo [INFO] Inno Setup 6 ready: %ISCC_EXE%

echo [1/5] Closing running GeminiControl.exe / Setup and cleaning old build files...
taskkill /F /IM GeminiControl.exe >nul 2>&1
taskkill /F /IM Setup_GeminiControl.exe >nul 2>&1
taskkill /F /IM SetupWizardUI.exe >nul 2>&1
timeout /t 1 /nobreak >nul
if exist "build" rmdir /s /q "build"
if exist "dist\GeminiControl" rmdir /s /q "dist\GeminiControl"
if exist "dist_installer" rmdir /s /q "dist_installer"
if exist "app\__pycache__" rmdir /s /q "app\__pycache__"

echo [2/5] Running Python syntax sanity check and installer UI build...
"%VENV_PY%" -m py_compile launcher.py app\config.py app\cua_adapter.py app\cloud_relay.py app\cloud_auth_window.py app\server.py app\desktop.py app\updater.py app\accounts.py app\triggers.py app\chat_bridge.py app\policy.py app\container_sync.py app\env_tools.py app\backup_hook.py app\interactions_agent.py
if errorlevel 1 (
  echo [ERROR] Python syntax check failed! Build aborted.
  if "%NO_PAUSE%"=="0" pause
  exit /b 1
)

if exist "installer_assets\SetupWizardUI.cs" (
  if exist "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe" (
    "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /platform:x64 /target:winexe /optimize+ /win32icon:robot_icon.ico /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:installer_assets\Microsoft.Web.WebView2.Core.dll /r:installer_assets\Microsoft.Web.WebView2.WinForms.dll /out:installer_assets\SetupWizardUI.exe installer_assets\SetupWizardUI.cs
    if errorlevel 1 (
      echo [ERROR] SetupWizardUI.exe compilation failed!
      if "%NO_PAUSE%"=="0" pause
      exit /b 1
    )
  )
)

echo [3/5] Compiling GeminiControl.exe with PyInstaller + cua-driver...
"%VENV_PY%" -m PyInstaller --noconfirm --clean "GeminiControl.spec"
if errorlevel 1 (
  echo [ERROR] PyInstaller build failed.
  if "%NO_PAUSE%"=="0" pause
  exit /b 1
)

if not exist "dist\GeminiControl\GeminiControl.exe" (
  echo [ERROR] dist\GeminiControl\GeminiControl.exe was not created.
  if "%NO_PAUSE%"=="0" pause
  exit /b 1
)
if not exist "dist\GeminiControl\_internal\cua-driver\cua-driver.exe" (
  echo [ERROR] cua-driver.exe was not bundled in dist\GeminiControl\_internal\cua-driver!
  if "%NO_PAUSE%"=="0" pause
  exit /b 1
)
if not exist "dist\GeminiControl\_internal\cua-driver\cua-driver-uia.exe" (
  echo [ERROR] cua-driver-uia.exe was not bundled in dist\GeminiControl\_internal\cua-driver!
  if "%NO_PAUSE%"=="0" pause
  exit /b 1
)

echo [4/5] Stripping and verifying zero personal cookies/accounts/settings in bundle...
for %%F in (accounts.json config.json cloud_auth.json tokens.json triggers.json chat_histories.json .env) do (
  if exist "dist\GeminiControl\%%F" del /f /q "dist\GeminiControl\%%F"
  if exist "dist\GeminiControl\_internal\%%F" del /f /q "dist\GeminiControl\_internal\%%F"
)
for %%D in (webview_profile webview_profiles backups logs captures) do (
  if exist "dist\GeminiControl\%%D" rmdir /s /q "dist\GeminiControl\%%D"
  if exist "dist\GeminiControl\_internal\%%D" rmdir /s /q "dist\GeminiControl\_internal\%%D"
)
"%VENV_PY%" -c "import os, sys; bad={'accounts.json','cloud_auth.json','config.json','tokens.json','triggers.json','chat_histories.json','webview_profile','webview_profiles','Cookies','Login Data'}; hits=[os.path.join(r,n) for r,ds,fs in os.walk('dist/GeminiControl') for n in ds+fs if n in bad]; print('\n'.join('[LEAK] '+h for h in hits)); sys.exit(1 if hits else 0)"
if errorlevel 1 (
  echo [ERROR] Personal user data detected in build output! Aborting installer creation.
  if "%NO_PAUSE%"=="0" pause
  exit /b 1
)

echo [5/5] Compiling Setup_GeminiControl.exe via Inno Setup 6...
"%ISCC_EXE%" "installer.iss"
if errorlevel 1 (
  echo [ERROR] Inno Setup compilation failed.
  if "%NO_PAUSE%"=="0" pause
  exit /b 1
)

if not exist "dist_installer\Setup_GeminiControl.exe" (
  echo [ERROR] Setup_GeminiControl.exe was not generated.
  if "%NO_PAUSE%"=="0" pause
  exit /b 1
)

for %%I in ("dist_installer\Setup_GeminiControl.exe") do set "SETUP_BYTES=%%~zI"
echo.
echo ====================================================================
echo   BUILD SUCCESSFUL!
echo   Installer: %CD%\dist_installer\Setup_GeminiControl.exe
echo   Size: %SETUP_BYTES% bytes
echo   Note: Personal cookies, Google accounts, and .venv were NOT touched.
echo ====================================================================
echo.
if "%NO_PAUSE%"=="0" (
  explorer /select,"%CD%\dist_installer\Setup_GeminiControl.exe"
  pause
)
endlocal
exit /b 0

:ensure_venv
set "SYS_PY="
where py >nul 2>&1
if not errorlevel 1 (
  py -3.12 -c "import sys" >nul 2>&1 && set "SYS_PY=py -3.12"
  if not defined SYS_PY py -3 -c "import sys" >nul 2>&1 && set "SYS_PY=py -3"
)
if not defined SYS_PY (
  where python >nul 2>&1 && python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1 && set "SYS_PY=python"
)
if not defined SYS_PY (
  echo [INFO] Python 3.10+ not found. Installing Python 3.12 via winget...
  where winget >nul 2>&1
  if errorlevel 1 (
    echo [ERROR] Python 3.10+ and winget are missing. Install Python 3.12 from https://www.python.org/downloads/
    exit /b 1
  )
  winget install --id Python.Python.3.12 -e --silent --accept-package-agreements --accept-source-agreements
  if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set SYS_PY="%LocalAppData%\Programs\Python\Python312\python.exe"
  if not defined SYS_PY if exist "%ProgramFiles%\Python312\python.exe" set SYS_PY="%ProgramFiles%\Python312\python.exe"
  if not defined SYS_PY (
    where python >nul 2>&1 && set "SYS_PY=python"
  )
)
if not defined SYS_PY (
  echo [ERROR] Could not locate Python after installation. Restart terminal and retry.
  exit /b 1
)
echo [INFO] Creating Python virtual environment in .venv ...
%SYS_PY% -m venv .venv
if errorlevel 1 (
  echo [ERROR] Failed to create .venv virtual environment.
  exit /b 1
)
exit /b 0

:find_iscc
set "ISCC_EXE="
for %%P in (
  "%LocalAppData%\Programs\Inno Setup 6\ISCC.exe"
  "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
  "%ProgramFiles%\Inno Setup 6\ISCC.exe"
) do (
  if not defined ISCC_EXE if exist %%P set "ISCC_EXE=%%~P"
)
if not defined ISCC_EXE (
  for /f "delims=" %%W in ('where ISCC.exe 2^>nul') do (
    if not defined ISCC_EXE set "ISCC_EXE=%%~W"
  )
)
exit /b 0
