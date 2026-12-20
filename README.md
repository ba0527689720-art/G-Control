# Gemini Control

[![Release v2.0.2](https://img.shields.io/github/v/release/ba0527689720-art/G-Control?color=0969da&label=Release&style=for-the-badge)](https://github.com/ba0527689720-art/G-Control/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS-1f2328?style=for-the-badge)](#quick-start)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776ab?style=for-the-badge)](#quick-start)

Desktop control server, multi-account Google AI Studio client, and autonomous OS/browser bridge powered by **WebView2**, **cua-driver (MIT)**, and **Google ADK-style environment tooling**.

> For pre-built Windows binaries, download **`Setup_GeminiControl.exe`** directly from the [Latest Release](https://github.com/ba0527689720-art/G-Control/releases/latest).

---

## Key Features

- **Native Desktop Shell & Docked Chat (`app/desktop.py`, `app/ui/index.html`)**
  - Frameless WinForms + WebView2 desktop interface with full RTL/Hebrew UI, light/dark themes, system tray minimization, auto-start on Windows login, and a built-in split browser view.
  - Non-blocking asynchronous `BeginInvoke` UI dispatch and per-profile WebView2 initialization queues to prevent UI-thread deadlocks.
- **Multi-Account Isolation & Cloud Relay (`app/accounts.py`, `app/cloud_relay.py`, `app/chat_bridge.py`)**
  - Isolated per-account WebView2 profiles, automated Google AI Studio project provisioning (Remix), and encrypted WebSocket/HTTP relay support.
- **Screen, Accessibility & Chromium CDP Control (`app/cua_adapter.py`)**
  - Powered by MIT-licensed `cua-driver` (`list_windows`, `get_window_state`, `get_desktop_state`, `zoom`, background input actions, and extension-less Chromium CDP `browser_*` tools) with telemetry explicitly disabled.
- **Safe File & Shell Toolset with Automatic Snapshots (`app/env_tools.py`, `app/backup_hook.py`)**
  - `ReadFile`, `EditFile`, `WriteFile`, `list_dir`, `find_files`, `grep_search`, and sync/async `Execute` (`manage_task`).
  - Automatic pre-modification snapshots under `backups/snapshots/` + SHA-256 index with instant rollback (`undo_file_edit`).
- **Safety Policy Gateway & Triggers (`app/policy.py`, `app/triggers.py`, `app/interactions_agent.py`)**
  - Configurable `full_access` and `safe` modes (interactive `ToolConfirmation` prompts) plus scheduled automation triggers and Gemini Interactions API agent loops.
- **Professional Windows Installer & Auto-Updater (`installer.iss`, `installer_assets/`, `app/updater.py`)**
  - Inno Setup 6 installer with custom WebView2 onboarding wizard (`SetupWizardUI.cs`) and in-app GitHub Releases update checks.

---

## Project Structure

```text
.
├── app/
│   ├── __init__.py
│   ├── accounts.py              # Multi-account pool & isolated profile management
│   ├── backup_hook.py           # Pre-edit/write file snapshot & rollback engine
│   ├── chat_bridge.py           # Docked/hidden Studio chat automation bridge
│   ├── cloud_auth_window.py     # Isolated cloud authentication window
│   ├── cloud_relay.py           # Remote relay client & WebView cookie sync
│   ├── config.py                # Cross-platform paths, settings & registry helpers
│   ├── cua_adapter.py           # MIT cua-driver process & MCP/CLI adapter
│   ├── desktop.py               # WinForms / WebView2 desktop host & JS API bridge
│   ├── env_tools.py             # File & shell environment toolset (sync + async)
│   ├── interactions_agent.py    # Multi-turn Gemini Interactions API agent loop
│   ├── policy.py                # Safety modes & per-tool permission gateway
│   ├── server.py                # Local HTTP gateway (/ui/*, /status, /action, ...)
│   ├── triggers.py              # Scheduled automation triggers
│   ├── updater.py               # GitHub Releases version check & installer runner
│   └── ui/
│       └── index.html           # Desktop control center frontend
├── installer_assets/
│   ├── SetupWizardUI.cs         # Custom WebView2 installer wizard (C#/.NET)
│   ├── installer_ui.html        # Installer wizard frontend
│   └── *.dll                    # WebView2 WinForms/Core interop assemblies
├── tests/
│   └── verify_server.py         # End-to-end API, BackupHook & PolicyEngine tests
├── launcher.py                  # PyInstaller entry point
├── GeminiControl.spec           # PyInstaller bundle specification
├── installer.iss                # Inno Setup 6 installer definition
├── build_setup.bat              # Clean one-click Windows build & installer script
├── ensure_env.ps1               # Windows Python venv & cua-driver bootstrapper
├── start_ui_9988.bat            # Launch Desktop UI on port 9988 (Windows)
├── start_9988.bat               # Launch headless background server (Windows)
├── stop_9988.bat                # Stop background server on port 9988 (Windows)
├── start_server.ps1             # Run local API server with custom port/mode
├── switch_to_9988.ps1           # Staging-to-9988 cutover helper
├── start_mac.sh / stop_mac.sh   # macOS launch & stop helpers
├── requirements.txt             # Python dependencies
└── POLICY.md                    # Privacy & safety policy (Hebrew)
```

---

## Quick Start

### Option 1: Windows Installer (Recommended)
1. Download `Setup_GeminiControl.exe` from [GitHub Releases](https://github.com/ba0527689720-art/G-Control/releases/latest).
2. Run the installer to install into `%LOCALAPPDATA%\Programs\GeminiControl` and follow the first-run setup wizard.

### Option 2: Run from Source (Windows / macOS)

**Prerequisites:** Python 3.10+, Microsoft Edge WebView2 Runtime (Windows), and `cua-driver`.

**Windows:**
```bat
:: Installs .venv, dependencies, and cua-driver automatically, then launches the Desktop UI
start_ui_9988.bat
```
Or headless server only:
```bat
start_9988.bat
```

**macOS:**
```bash
./start_mac.sh          # Desktop UI
./start_mac.sh --headless
```

---

## Building the Windows Installer

Requires Python 3.10+ (with `.venv` configured), .NET Framework `csc.exe` (built into Windows), `cua-driver`, and [Inno Setup 6](https://jrsoftware.org/isinfo.php).

```bat
build_setup.bat
```

The script performs a clean build:
1. Cleans previous `build/`, `dist/`, and `dist_installer/` artifacts.
2. Runs Python syntax verification and compiles `installer_assets/SetupWizardUI.exe`.
3. Bundles `GeminiControl.exe` + `cua-driver` via PyInstaller (`GeminiControl.spec`).
4. Verifies zero personal data, cookies, or config files exist in `dist/`.
5. Packages `dist_installer/Setup_GeminiControl.exe` via Inno Setup 6 (`installer.iss`).

---

## Testing

Run the end-to-end verification suite against staging port `9989`:

```bat
.venv\Scripts\python.exe tests\verify_server.py
```

---

## User Data & Privacy

All runtime configuration, connected Google account profiles, backups, and logs are stored strictly in the user’s local application data directory—completely separate from installation and repository files:

- **Windows:** `%LOCALAPPDATA%\GeminiControl`
- **macOS:** `~/Library/Application Support/GeminiControl`

See [POLICY.md](POLICY.md) for full details on local storage, safety modes, and user permissions.
