$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir = Join-Path $Root ".venv"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile = Join-Path $Root "requirements.txt"
$CfgFile = Join-Path $Root "config.json"

function Find-RealPython {
    $candidates = New-Object System.Collections.Generic.List[string]
    foreach ($cmdName in @("py", "python", "python3")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and ($cmd.Source -notlike "*\WindowsApps\*")) {
            if ($cmdName -eq "py") {
                try {
                    $resolved = & $cmd.Source -3 -c "import sys; print(sys.executable)" 2>$null
                    if ($resolved -and (Test-Path $resolved)) { $candidates.Add($resolved.Trim()) }
                } catch {}
            } else {
                $candidates.Add($cmd.Source)
            }
        }
    }
    foreach ($regRoot in @("HKCU:\Software\Python\PythonCore", "HKLM:\Software\Python\PythonCore", "HKLM:\Software\WOW6432Node\Python\PythonCore")) {
        if (Test-Path $regRoot) {
            Get-ChildItem -Path $regRoot -ErrorAction SilentlyContinue | Sort-Object PSChildName -Descending | ForEach-Object {
                $ip = Join-Path $_.PSPath "InstallPath"
                if (Test-Path $ip) {
                    try {
                        $props = Get-ItemProperty -Path $ip -ErrorAction SilentlyContinue
                        if ($props.ExecutablePath -and (Test-Path $props.ExecutablePath)) { $candidates.Add($props.ExecutablePath) }
                        elseif ($props."(default)") {
                            $p = Join-Path $props."(default)" "python.exe"
                            if (Test-Path $p) { $candidates.Add($p) }
                        }
                    } catch {}
                }
            }
        }
    }
    foreach ($base in @("$env:LOCALAPPDATA\Programs\Python", "C:\Program Files", "C:\Program Files (x86)", "D:\Programs\Python")) {
        if (Test-Path $base) {
            Get-ChildItem -Path $base -Filter "Python3*" -Directory -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending | ForEach-Object {
                    $p = Join-Path $_.FullName "python.exe"
                    if (Test-Path $p) { $candidates.Add($p) }
                }
        }
    }
    foreach ($c in ($candidates | Select-Object -Unique)) {
        try {
            $ok = & $c -c "import sys; print(int(sys.version_info >= (3, 10)))" 2>$null
            if ($ok -and $ok.Trim() -eq "1") { return $c }
        } catch {}
    }
    return $null
}

function Test-VenvWorks {
    if (-not (Test-Path $VenvPy)) { return $false }
    $cfg = Join-Path $VenvDir "pyvenv.cfg"
    if (Test-Path $cfg) {
        $homeLine = Get-Content $cfg -ErrorAction SilentlyContinue | Where-Object { $_ -match "^home\s*=" } | Select-Object -First 1
        if ($homeLine) {
            $homeDir = ($homeLine -split "=", 2)[1].Trim()
            if ($homeDir -and -not (Test-Path $homeDir)) { return $false }
        }
    }
    try {
        & $VenvPy -c "import sys" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Test-VenvImports {
    if (-not (Test-Path $VenvPy)) { return $false }
    try {
        & $VenvPy -c "import webview, websockets, pydantic, requests, google.genai, mcp, truststore" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Find-CuaDriver {
    $cmd = Get-Command "cua-driver" -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and (Test-Path $cmd.Source)) { return $cmd.Source }
    foreach ($p in @(
        "$env:LOCALAPPDATA\Programs\Cua\cua-driver\bin\cua-driver.exe",
        "$env:LOCALAPPDATA\Programs\trycua\cua-driver-rs\bin\cua-driver.exe",
        "$env:LOCALAPPDATA\Programs\Cua\cua-driver-local\bin\cua-driver-local.exe"
    )) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

# 0. Unblock downloaded .NET/WebView2 binaries (Zone.Identifier breaks pythonnet CLR)
foreach ($uDir in @($Root, (Join-Path $VenvDir "Lib\site-packages\pythonnet"), (Join-Path $VenvDir "Lib\site-packages\webview"))) {
    if (Test-Path $uDir) {
        Get-ChildItem -LiteralPath $uDir -Include *.dll,*.exe,*.ps1,*.bat -Recurse -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue
    }
}

# 1. Ensure Python 3.10+
$sysPy = Find-RealPython
if (-not $sysPy) {
    Write-Host "[setup] Python 3.10+ not found. Installing Python 3.12..."
    $wingetPath = $null
    $wingetCmd = Get-Command winget -ErrorAction SilentlyContinue
    if ($wingetCmd -and $wingetCmd.Source -and (Test-Path $wingetCmd.Source)) {
        $wingetPath = $wingetCmd.Source
    } elseif ($env:LOCALAPPDATA -and (Test-Path "$env:LOCALAPPDATA\Microsoft\WindowsApps\winget.exe")) {
        $wingetPath = "$env:LOCALAPPDATA\Microsoft\WindowsApps\winget.exe"
    }
    if ($wingetPath) {
        Write-Host "[setup] Installing Python 3.12 via winget ($wingetPath)..."
        try {
            & $wingetPath install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements --silent
        } catch {}
        Start-Sleep -Seconds 2
        $sysPy = Find-RealPython
    }
    if (-not $sysPy) {
        Write-Host "[setup] Downloading official Python 3.12 installer from python.org..."
        $pyInstaller = Join-Path $env:TEMP "python-3.12.10-amd64.exe"
        $pyTarget = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312"
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe" -OutFile $pyInstaller -UseBasicParsing
        Start-Process -FilePath $pyInstaller -ArgumentList "/quiet InstallAllUsers=0 TargetDir=`"$pyTarget`" PrependPath=1 Include_test=0 Include_launcher=1" -Wait
        Remove-Item -Force -ErrorAction SilentlyContinue $pyInstaller
        Start-Sleep -Seconds 2
        $sysPy = Find-RealPython
    }
    if (-not $sysPy) {
        throw "Python installation finished but python.exe could not be located."
    }
}

# 2. Ensure .venv points to an existing Python and has all required packages
$rebuiltVenv = $false
if (-not (Test-VenvWorks)) {
    Write-Host "[setup] Rebuilding .venv using $sysPy..."
    if (Test-Path $VenvDir) {
        Remove-Item -LiteralPath $VenvDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    & $sysPy -m venv $VenvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPy)) {
        throw "Failed to create virtual environment at $VenvDir"
    }
    $rebuiltVenv = $true
}

if ($rebuiltVenv -or -not (Test-VenvImports)) {
    Write-Host "[setup] Installing Python dependencies from requirements.txt..."
    & $VenvPy -m pip install --upgrade pip --disable-pip-version-check
    & $VenvPy -m pip install -r $ReqFile --disable-pip-version-check
    if ($LASTEXITCODE -ne 0 -or -not (Test-VenvImports)) {
        throw "Failed to install required Python packages from $ReqFile"
    }
}

# 3. Ensure cua-driver.exe v0.84.0 is installed with telemetry disabled
$targetCuaVer = "0.84.0"
$cuaExe = Find-CuaDriver
$needsCuaInstall = (-not $cuaExe)
if ($cuaExe) {
    try {
        $curCuaVer = (& $cuaExe --version 2>$null | Out-String)
        if ($curCuaVer -notmatch [regex]::Escape($targetCuaVer)) {
            $needsCuaInstall = $true
        }
    } catch { $needsCuaInstall = $true }
}
if ($needsCuaInstall) {
    Write-Host "[setup] Installing cua-driver v$targetCuaVer..."
    $env:CUA_DRIVER_RS_VERSION = $targetCuaVer
    $localInstaller = Join-Path $Root "vendor\cua\libs\cua-driver\scripts\install.ps1"
    if (Test-Path $localInstaller) {
        & $localInstaller -NoConnect -NoTest
    } else {
        $env:CUA_DRIVER_NO_CONNECT = "1"
        $env:CUA_DRIVER_NO_TEST = "1"
        Invoke-RestMethod -Uri "https://cua.ai/driver/install.ps1" | Invoke-Expression
    }
    $cuaExe = Find-CuaDriver
    if (-not $cuaExe) {
        throw "cua-driver installation completed but cua-driver.exe was not found."
    }
}

try {
    $env:CUA_TELEMETRY = "0"
    & $cuaExe telemetry disable 2>$null | Out-Null
} catch {}

# 4. Ensure config.json workspace_dir points to an existing folder on this PC
if (Test-Path $CfgFile) {
    try {
        $rawCfg = Get-Content -LiteralPath $CfgFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($rawCfg -and $rawCfg.workspace_dir -and -not (Test-Path $rawCfg.workspace_dir)) {
            $rawCfg.workspace_dir = $env:USERPROFILE
            $jsonOut = $rawCfg | ConvertTo-Json -Depth 6
            [System.IO.File]::WriteAllText($CfgFile, $jsonOut, (New-Object System.Text.UTF8Encoding($false)))
            Write-Host "[setup] Updated workspace_dir to $env:USERPROFILE"
        }
    } catch {}
}

Write-Host "[setup] Environment ready."
