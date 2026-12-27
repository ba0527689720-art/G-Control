# -*- coding: utf-8 -*-
"""Cross-platform (Windows & macOS & Linux) server configuration, paths, and tool rules."""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_VERSION = "2.0.3"
APP_NAME = "Gemini Control"
UPDATE_URL = "https://api.github.com/repos/ba0527689720-art/G-Control/releases/latest"
UPDATE_WEB_LATEST_URL = "https://github.com/ba0527689720-art/G-Control/releases/latest"
CONTAINER_REPO_URL = "https://github.com/ba0527689720-art/G.C.I"
CONTAINER_ATOM_URL = "https://github.com/ba0527689720-art/G.C.I/commits/main.atom"
CONTAINER_RAW_BASE = "https://raw.githubusercontent.com/ba0527689720-art/G.C.I/main"

_SSL_CONFIGURED = False


def configure_system_ssl() -> bool:
    """Inject Windows/OS native root & intermediate CAs (NetFree / proxies) into ssl."""
    global _SSL_CONFIGURED
    if _SSL_CONFIGURED:
        return True
    try:
        import truststore  # type: ignore

        truststore.inject_into_ssl()
        _SSL_CONFIGURED = True
        return True
    except Exception:
        return False


configure_system_ssl()


def get_app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_user_data_dir() -> Path:
    override = (os.environ.get("CUA_CONTROL_DATA_DIR") or os.environ.get("CUA_CONTROL_BASE_DIR") or "").strip()
    if override:
        return Path(os.path.expanduser(os.path.expandvars(override))).resolve()
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return (Path(local_app) / "GeminiControl").resolve()
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Application Support" / "GeminiControl").resolve()
    return (Path.home() / ".config" / "GeminiControl").resolve()


DEFAULT_INSTALL_DIR = get_app_base_dir()
DEFAULT_DATA_DIR = get_user_data_dir()
DEFAULT_BASE_DIR = DEFAULT_DATA_DIR
WINDOWS_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
WINDOWS_RUN_VALUE_NAME = "GeminiControl"


def resolve_app_asset(filename: str, base_dir: Path | str | None = None) -> Path:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / filename)
    candidates.append(DEFAULT_INSTALL_DIR / filename)
    candidates.append(get_app_base_dir() / filename)
    candidates.append(Path(__file__).resolve().parent.parent / filename)
    if base_dir is not None:
        candidates.append(Path(base_dir) / filename)
    for cand in candidates:
        try:
            if cand.exists():
                return cand
        except Exception:
            pass
    return candidates[0]


def get_windows_autostart() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, WINDOWS_RUN_VALUE_NAME)
            return bool(str(val or "").strip())
    except FileNotFoundError:
        return False
    except Exception:
        return False


def build_windows_autostart_command(base_dir: Path, port: int) -> str:
    if getattr(sys, "frozen", False):
        return f"\"{Path(sys.executable).resolve()}\" --port {int(port)}"
    bdir = Path(base_dir).resolve()
    install_dir = get_app_base_dir().resolve()
    py_exe = Path(sys.executable).resolve()
    pyw = py_exe.with_name("pythonw.exe")
    runner = pyw if pyw.exists() else py_exe
    code = f"import os,sys; os.chdir(r\x27{install_dir}\x27); sys.path.insert(0, r\x27{install_dir}\x27); from app.desktop import main; sys.exit(main())"
    return f"\"{runner}\" -c \"{code}\" --port {int(port)}"


def set_windows_autostart(enabled: bool, base_dir: Path, port: int = 9988) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                cmd = build_windows_autostart_command(base_dir, port)
                winreg.SetValueEx(key, WINDOWS_RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, WINDOWS_RUN_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


def _default_legacy_tokens_path() -> Path:
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "Programs" / "GeminiControl" / "tokens.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "GeminiControl" / "tokens.json"
    return Path.home() / ".config" / "GeminiControl" / "tokens.json"


def find_cua_driver_binary(explicit_path: str | None = None) -> Path:
    """Locate cua-driver binary cleanly across Windows, macOS, and Linux."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(os.path.expanduser(os.path.expandvars(explicit_path))))
    env_exe = os.environ.get("CUA_DRIVER_EXE")
    if env_exe:
        candidates.append(Path(os.path.expanduser(os.path.expandvars(env_exe))))

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.extend([
            Path(meipass) / "cua-driver" / "cua-driver.exe",
            Path(meipass) / "cua-driver" / "cua-driver",
        ])
    install_dir = get_app_base_dir()
    candidates.extend([
        install_dir / "_internal" / "cua-driver" / "cua-driver.exe",
        install_dir / "cua-driver" / "cua-driver.exe",
        install_dir / "cua-driver" / "cua-driver",
        Path(__file__).resolve().parent.parent / "cua-driver" / "cua-driver.exe",
    ])

    which_bin = shutil.which("cua-driver") or shutil.which("cua-driver-local")
    if which_bin:
        candidates.append(Path(which_bin))

    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        candidates.extend([
            Path(local_app) / "Programs" / "Cua" / "cua-driver" / "bin" / "cua-driver.exe",
            Path(local_app) / "Programs" / "trycua" / "cua-driver-rs" / "bin" / "cua-driver.exe",
            Path(local_app) / "Programs" / "Cua" / "cua-driver-local" / "bin" / "cua-driver-local.exe",
        ])
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/CuaDriver.app/Contents/MacOS/cua-driver"),
            Path.home() / "Applications" / "CuaDriver.app" / "Contents/MacOS/cua-driver",
            Path("/opt/homebrew/bin/cua-driver"),
            Path("/usr/local/bin/cua-driver"),
            Path.home() / ".local" / "bin" / "cua-driver",
            Path.home() / "Library" / "Application Support" / "Cua" / "cua-driver" / "bin" / "cua-driver",
        ])
    else:
        candidates.extend([
            Path.home() / ".local" / "bin" / "cua-driver",
            Path("/usr/local/bin/cua-driver"),
            Path("/usr/bin/cua-driver"),
        ])

    for cand in candidates:
        try:
            if cand.exists() and cand.is_file():
                return cand
        except Exception:
            pass
    return candidates[0] if candidates else Path("cua-driver")


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 9988
    base_dir: Path = DEFAULT_DATA_DIR
    workspace_dir: Path = field(default_factory=lambda: Path.home().resolve())
    backups_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR / "backups")
    logs_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR / "logs")
    captures_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR / "captures")
    tokens_file: Path = field(default_factory=lambda: DEFAULT_DATA_DIR / "tokens.json")
    legacy_tokens_file: Path = field(default_factory=_default_legacy_tokens_path)
    cua_driver_exe: Path = field(default_factory=find_cua_driver_binary)
    safety_mode: str = "full_access"  # "full_access" | "safe"
    max_output_chars: int = 30_000
    default_exec_timeout: int = 30
    require_auth: bool = True
    allow_outside_workspace: bool = True
    allowed_tools: list[str] = field(default_factory=list)
    disabled_tools: list[str] = field(default_factory=list)
    confirm_tools: list[str] = field(default_factory=list)
    cloud_server_url: str = ""
    cloud_pin: str = ""
    cloud_auto_connect: bool = True
    cloud_auth_file: Path = field(default_factory=lambda: DEFAULT_DATA_DIR / "cloud_auth.json")
    webview_profile_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR / "webview_profile")
    studio_url: str = "https://aistudio.google.com/apps/68af8ba8-dc8b-416b-adcf-29777e837a4c?showAssistant=true&showPreview=true"
    auto_start_windows: bool = False
    minimize_to_tray: bool = True
    auto_close_agent_browser: bool = False
    focus_steal_policy: str = "ask"  # "ask" | "allow" | "block"
    task_complete_notify: bool = True
    agent_background_launch: bool = True
    onboarding_completed: bool = False
    voice_hotkey_enabled: bool = True
    voice_hotkey_key: str = "ctrl_double"
    voice_send_delay_ms: int = 1500
    voice_hotkey_global: bool = True

    def ensure_directories(self) -> None:
        for d in (
            self.base_dir,
            self.backups_dir,
            self.logs_dir,
            self.captures_dir,
            self.webview_profile_dir,
            self.base_dir / "webview_profiles",
        ):
            d.mkdir(parents=True, exist_ok=True)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "app_version": APP_VERSION,
            "port": self.port,
            "data_dir": str(self.base_dir),
            "workspace_dir": str(self.workspace_dir),
            "safety_mode": self.safety_mode,
            "max_output_chars": self.max_output_chars,
            "default_exec_timeout": self.default_exec_timeout,
            "require_auth": self.require_auth,
            "allow_outside_workspace": self.allow_outside_workspace,
            "allowed_tools": list(self.allowed_tools),
            "disabled_tools": list(self.disabled_tools),
            "confirm_tools": list(self.confirm_tools),
            "cua_driver_exe": str(self.cua_driver_exe),
            "cloud_server_url": self.cloud_server_url,
            "cloud_pin": self.cloud_pin,
            "cloud_auto_connect": bool(self.cloud_auto_connect),
            "studio_url": self.studio_url,
            "auto_start_windows": bool(self.auto_start_windows),
            "minimize_to_tray": bool(self.minimize_to_tray),
            "auto_close_agent_browser": bool(self.auto_close_agent_browser),
            "focus_steal_policy": self.focus_steal_policy if self.focus_steal_policy in ("ask", "allow", "block") else "ask",
            "task_complete_notify": bool(self.task_complete_notify),
            "agent_background_launch": bool(self.agent_background_launch),
            "onboarding_completed": bool(self.onboarding_completed),
            "voice_hotkey_enabled": bool(self.voice_hotkey_enabled),
            "voice_hotkey_key": str(self.voice_hotkey_key or "ctrl_double"),
            "voice_send_delay_ms": max(500, min(4000, int(self.voice_send_delay_ms or 1500))),
            "voice_hotkey_global": bool(self.voice_hotkey_global),
        }


def save_config(cfg: ServerConfig) -> Path:
    cfg.base_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg.base_dir / "config.json"
    existing: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if not isinstance(existing, dict):
                existing = {}
        except Exception:
            existing = {}

    existing.update({
        "port": int(cfg.port),
        "workspace_dir": str(cfg.workspace_dir),
        "safety_mode": cfg.safety_mode,
        "max_output_chars": int(cfg.max_output_chars),
        "default_exec_timeout": int(cfg.default_exec_timeout),
        "require_auth": bool(cfg.require_auth),
        "allow_outside_workspace": bool(cfg.allow_outside_workspace),
        "allowed_tools": sorted(set(str(t) for t in cfg.allowed_tools if t)),
        "disabled_tools": sorted(set(str(t) for t in cfg.disabled_tools if t)),
        "confirm_tools": sorted(set(str(t) for t in cfg.confirm_tools if t)),
        "cloud_server_url": str(cfg.cloud_server_url or "").strip(),
        "cloud_pin": str(cfg.cloud_pin or "").strip(),
        "cloud_auto_connect": bool(cfg.cloud_auto_connect),
        "studio_url": str(cfg.studio_url or "").strip(),
        "auto_start_windows": bool(cfg.auto_start_windows),
        "minimize_to_tray": bool(cfg.minimize_to_tray),
        "auto_close_agent_browser": bool(cfg.auto_close_agent_browser),
        "focus_steal_policy": cfg.focus_steal_policy if cfg.focus_steal_policy in ("ask", "allow", "block") else "ask",
        "task_complete_notify": bool(cfg.task_complete_notify),
        "agent_background_launch": bool(cfg.agent_background_launch),
        "onboarding_completed": bool(cfg.onboarding_completed),
        "voice_hotkey_enabled": bool(cfg.voice_hotkey_enabled),
        "voice_hotkey_key": str(cfg.voice_hotkey_key or "ctrl_double"),
        "voice_send_delay_ms": max(500, min(4000, int(cfg.voice_send_delay_ms or 1500))),
        "voice_hotkey_global": bool(cfg.voice_hotkey_global),
    })
    cfg_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    return cfg_path


def load_config(port_override: int | None = None) -> ServerConfig:
    base_dir = get_user_data_dir()
    port = port_override if port_override is not None else int(os.environ.get("CUA_CONTROL_PORT", "9988"))
    safety_mode = os.environ.get("CUA_CONTROL_SAFETY_MODE", "full_access").strip().lower()
    if safety_mode not in ("full_access", "safe"):
        safety_mode = "full_access"

    cfg_path = base_dir / "config.json"
    workspace_dir = Path.home().resolve()
    explicit_cua: str | None = None
    max_output_chars = 30_000
    default_exec_timeout = 30
    require_auth = True
    allow_outside_workspace = True
    allowed_tools: list[str] = []
    disabled_tools: list[str] = []
    confirm_tools: list[str] = []
    cloud_server_url = os.environ.get("CUA_CLOUD_URL", "").strip()
    cloud_pin = os.environ.get("CUA_CLOUD_PIN", "").strip()
    cloud_auto_connect = True
    studio_url = "https://aistudio.google.com/apps/1993db78-e593-4b27-9086-7d6af017496c?showAssistant=true"
    auto_start_windows = False
    minimize_to_tray = True
    auto_close_agent_browser = False
    focus_steal_policy = "ask"
    task_complete_notify = True
    agent_background_launch = True
    onboarding_completed = False
    voice_hotkey_enabled = True
    voice_hotkey_key = "ctrl_double"
    voice_send_delay_ms = 1500
    voice_hotkey_global = True

    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                if "port" in raw and port_override is None:
                    port = int(raw["port"])
                if raw.get("safety_mode") in ("full_access", "safe") and "CUA_CONTROL_SAFETY_MODE" not in os.environ:
                    safety_mode = raw["safety_mode"]
                if raw.get("workspace_dir"):
                    expanded = os.path.expanduser(os.path.expandvars(str(raw["workspace_dir"])))
                    if not expanded.startswith("%"):
                        workspace_dir = Path(expanded).resolve()
                if raw.get("cua_driver_exe"):
                    explicit_cua = str(raw["cua_driver_exe"])
                if raw.get("max_output_chars") is not None:
                    max_output_chars = max(2000, int(raw["max_output_chars"]))
                if raw.get("default_exec_timeout") is not None:
                    default_exec_timeout = max(1, int(raw["default_exec_timeout"]))
                if raw.get("require_auth") is not None:
                    require_auth = bool(raw["require_auth"])
                if raw.get("allow_outside_workspace") is not None:
                    allow_outside_workspace = bool(raw["allow_outside_workspace"])
                if isinstance(raw.get("allowed_tools"), list):
                    allowed_tools = [str(t) for t in raw["allowed_tools"] if t]
                if isinstance(raw.get("disabled_tools"), list):
                    disabled_tools = [str(t) for t in raw["disabled_tools"] if t]
                if isinstance(raw.get("confirm_tools"), list):
                    confirm_tools = [str(t) for t in raw["confirm_tools"] if t]
                if raw.get("cloud_server_url") is not None and "CUA_CLOUD_URL" not in os.environ:
                    cloud_server_url = str(raw["cloud_server_url"]).strip()
                if raw.get("cloud_pin") is not None and "CUA_CLOUD_PIN" not in os.environ:
                    cloud_pin = str(raw["cloud_pin"]).strip()
                if raw.get("cloud_auto_connect") is not None:
                    cloud_auto_connect = bool(raw["cloud_auto_connect"])
                if raw.get("studio_url"):
                    studio_url = str(raw["studio_url"]).strip()
                if "auto_start_windows" in raw:
                    auto_start_windows = bool(raw["auto_start_windows"])
                if "minimize_to_tray" in raw:
                    minimize_to_tray = bool(raw["minimize_to_tray"])
                if "auto_close_agent_browser" in raw:
                    auto_close_agent_browser = bool(raw["auto_close_agent_browser"])
                if str(raw.get("focus_steal_policy") or "").strip().lower() in ("ask", "allow", "block"):
                    focus_steal_policy = str(raw.get("focus_steal_policy")).strip().lower()
                if "task_complete_notify" in raw:
                    task_complete_notify = bool(raw["task_complete_notify"])
                if "agent_background_launch" in raw:
                    agent_background_launch = bool(raw["agent_background_launch"])
                if "onboarding_completed" in raw:
                    onboarding_completed = bool(raw["onboarding_completed"])
                if "voice_hotkey_enabled" in raw:
                    voice_hotkey_enabled = bool(raw["voice_hotkey_enabled"])
                if str(raw.get("voice_hotkey_key") or "").strip():
                    voice_hotkey_key = str(raw["voice_hotkey_key"]).strip()[:64]
                if raw.get("voice_send_delay_ms") is not None:
                    voice_send_delay_ms = max(500, min(4000, int(raw["voice_send_delay_ms"])))
                if "voice_hotkey_global" in raw:
                    voice_hotkey_global = bool(raw["voice_hotkey_global"])
        except Exception:
            pass

    if sys.platform == "win32":
        auto_start_windows = get_windows_autostart()

    # Apply one-time preferences seeded by Setup_GeminiControl.exe installer (if present)
    installer_prefs_path = base_dir / "installer_prefs.json"
    prefs_applied = False
    if installer_prefs_path.exists():
        try:
            prefs = json.loads(installer_prefs_path.read_text(encoding="utf-8-sig"))
            if isinstance(prefs, dict):
                if "minimize_to_tray" in prefs:
                    minimize_to_tray = bool(prefs["minimize_to_tray"])
                if "auto_start_windows" in prefs:
                    auto_start_windows = bool(prefs["auto_start_windows"])
                    if sys.platform == "win32":
                        set_windows_autostart(auto_start_windows, base_dir, port)
                prefs_applied = True
        except Exception:
            pass
        try:
            installer_prefs_path.unlink(missing_ok=True)
        except Exception:
            pass

    cfg = ServerConfig(
        port=port,
        base_dir=base_dir,
        workspace_dir=workspace_dir,
        backups_dir=base_dir / "backups",
        logs_dir=base_dir / "logs",
        captures_dir=base_dir / "captures",
        tokens_file=base_dir / "tokens.json",
        legacy_tokens_file=_default_legacy_tokens_path(),
        cua_driver_exe=find_cua_driver_binary(explicit_cua),
        safety_mode=safety_mode,
        max_output_chars=max_output_chars,
        default_exec_timeout=default_exec_timeout,
        require_auth=require_auth,
        allow_outside_workspace=allow_outside_workspace,
        allowed_tools=allowed_tools,
        disabled_tools=disabled_tools,
        confirm_tools=confirm_tools,
        cloud_server_url=cloud_server_url,
        cloud_pin=cloud_pin,
        cloud_auto_connect=cloud_auto_connect,
        cloud_auth_file=base_dir / "cloud_auth.json",
        webview_profile_dir=base_dir / "webview_profile",
        studio_url=studio_url,
        auto_start_windows=auto_start_windows,
        minimize_to_tray=minimize_to_tray,
        auto_close_agent_browser=auto_close_agent_browser,
        focus_steal_policy=focus_steal_policy,
        task_complete_notify=task_complete_notify,
        agent_background_launch=agent_background_launch,
        onboarding_completed=onboarding_completed,
        voice_hotkey_enabled=voice_hotkey_enabled,
        voice_hotkey_key=voice_hotkey_key,
        voice_send_delay_ms=voice_send_delay_ms,
        voice_hotkey_global=voice_hotkey_global,
    )
    cfg.ensure_directories()
    if prefs_applied or not cfg_path.exists():
        try:
            save_config(cfg)
        except Exception:
            pass
    return cfg
