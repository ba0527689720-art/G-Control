# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Gemini Control desktop app (clean code + static assets only)."""

import os
import shutil
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

block_cipher = None
ROOT = Path(SPECPATH).resolve()

hidden_imports = [
    "app",
    "app.desktop",
    "app.cloud_auth_window",
    "app.server",
    "app.config",
    "app.updater",
    "app.accounts",
    "app.triggers",
    "app.chat_bridge",
    "app.cloud_relay",
    "app.cua_adapter",
    "app.env_tools",
    "app.interactions_agent",
    "app.policy",
    "app.backup_hook",
    "app.container_sync",
    "app.image_opt",
    "truststore",
    "webview",
    "webview.platforms.winforms",
    "clr",
    "pythonnet",
    "winreg",
    "pythoncom",
    "pywintypes",
    "win32com",
    "win32com.client",
    "win32com.propsys",
    "win32com.propsys.propsys",
    "win32com.propsys.pscon",
    "mcp",
    "mcp.client",
    "mcp.client.stdio",
    "google.genai",
    "uvicorn",
    "starlette",
    "websockets",
    "pydantic",
    "requests",
    "certifi",
]

datas = [
    (str(ROOT / "app" / "ui" / "index.html"), "app/ui"),
    (str(ROOT / "robot_icon.ico"), "."),
    (str(ROOT / "gemini_robot.png"), "."),
    (str(ROOT / "background.png"), "."),
]
binaries = []

def _find_cua_driver_dir() -> Path:
    candidates = [
        ROOT / "cua-driver",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Cua" / "cua-driver" / "bin",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "trycua" / "cua-driver-rs" / "bin",
        Path.home() / ".cua-driver" / "packages" / "current",
    ]
    which_cua = shutil.which("cua-driver") or shutil.which("cua-driver-local")
    if which_cua:
        candidates.insert(1, Path(which_cua).resolve().parent)
    for d in candidates:
        try:
            if (d / "cua-driver.exe").is_file():
                return d
        except Exception:
            pass
    raise FileNotFoundError("cua-driver.exe not found! Install cua-driver before building the installer.")

_cua_dir = _find_cua_driver_dir()
for _bin in _cua_dir.iterdir():
    if _bin.is_file() and _bin.suffix.lower() in (".exe", ".dll"):
        binaries.append((str(_bin), "cua-driver"))

for pkg in ("webview", "pythonnet", "clr_loader", "mcp", "google.genai", "websockets", "uvicorn", "starlette", "pydantic", "truststore"):
    try:
        pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
        datas.extend(pkg_datas)
        binaries.extend(pkg_bins)
        hidden_imports.extend(pkg_hidden)
    except Exception:
        pass

a = Analysis(
    [str(ROOT / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(dict.fromkeys(hidden_imports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "scipy",
        "pandas",
        "pytest",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GeminiControl",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "robot_icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="GeminiControl",
)
