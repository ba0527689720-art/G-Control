# -*- coding: utf-8 -*-
"""Persistent MCP stdio client and bridge adapter for cua-driver (MIT-only, telemetry disabled).

Cross-platform Windows + macOS + Linux adapter aligned with cua-driver v0.84.0:
- Packed v0.82+ MCP surface: apps, computer, browser, recording
- Observation (unlisted callable): list_apps, list_windows, get_window_state, get_desktop_state,
  verify_state, zoom, get_screen_size, get_cursor_position, debug_window_info, parse_visual_regions
- Native actions: click, double_click, right_click, move_cursor, drag, scroll,
  type_text, set_value, press_key, hotkey, launch_app, kill_app, bring_to_front,
  set_window_frame, invoke_menu, clipboard_read, clipboard_write, run_steps, run_script
- Cursor & Recording: set_agent_cursor_enabled, set_agent_cursor_motion, get_agent_cursor_state,
  set_agent_cursor_theme, set_agent_cursor_badge, start_recording, stop_recording,
  get_recording_state
- Browser actions: get_browser_state, browser_prepare, browser_navigate, browser_motion_policy,
  browser_click, browser_type, browser_select, browser_dialog, browser_set_input_files,
  browser_download, browser_pointer, page
- Session/Config/Diagnostics: start_session, get_session, list_sessions, end_session,
  check_permissions, health_report, get_config, set_config, get_guide, check_for_update,
  install_extension
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

CUA_TOOLS = {
    "apps",
    "computer",
    "browser",
    "recording",
    "list_apps",
    "list_windows",
    "get_window_state",
    "get_desktop_state",
    "verify_state",
    "launch_app",
    "kill_app",
    "bring_to_front",
    "set_window_frame",
    "invoke_menu",
    "debug_window_info",
    "click",
    "double_click",
    "right_click",
    "drag",
    "type_text",
    "press_key",
    "hotkey",
    "set_value",
    "scroll",
    "clipboard_read",
    "clipboard_write",
    "get_screen_size",
    "get_cursor_position",
    "move_cursor",
    "set_agent_cursor_enabled",
    "set_agent_cursor_motion",
    "get_agent_cursor_state",
    "set_agent_cursor_theme",
    "set_agent_cursor_badge",
    "check_permissions",
    "health_report",
    "get_config",
    "set_config",
    "zoom",
    "page",
    "get_browser_state",
    "browser_prepare",
    "browser_navigate",
    "browser_motion_policy",
    "browser_click",
    "browser_type",
    "browser_select",
    "browser_dialog",
    "browser_set_input_files",
    "browser_download",
    "browser_pointer",
    "start_recording",
    "stop_recording",
    "get_recording_state",
    "start_session",
    "get_session",
    "list_sessions",
    "end_session",
    "get_guide",
    "run_steps",
    "run_script",
    "check_for_update",
    "install_extension",
    "parse_visual_regions",
}


class CuaDriverAdapter:
    """Thread-safe persistent MCP stdio bridge to cua-driver on Windows and macOS."""

    def __init__(self, cua_driver_exe: Path, captures_dir: Path):
        self.cua_driver_exe = Path(cua_driver_exe)
        self.captures_dir = Path(captures_dir).resolve()
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0
        self._initialized = False
        self._screen_dims_cache: tuple[int, int] | None = None
        self._screen_dims_ts: float = 0.0

    def _resolve_executable(self) -> str:
        if self.cua_driver_exe.exists() and self.cua_driver_exe.is_file():
            return str(self.cua_driver_exe)
        found = shutil.which(str(self.cua_driver_exe)) or shutil.which("cua-driver") or shutil.which("cua-driver-local")
        if found:
            self.cua_driver_exe = Path(found)
            return found
        hint = (
            "Install cua-driver (macOS: brew install trycua/tap/cua-driver or place CuaDriver.app in /Applications)"
            if sys.platform == "darwin"
            else f"cua-driver binary not found at: {self.cua_driver_exe}"
        )
        raise FileNotFoundError(hint)

    def _ensure_daemon_running(self, exe_path: str) -> None:
        try:
            cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            chk = subprocess.run(
                [exe_path, "autostart", "status"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=cflags,
            )
            out = (chk.stdout or "").lower()
            if "registered (not running)" in out or ("not running" in out and "registered" in out):
                subprocess.run(
                    [exe_path, "autostart", "kick"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                    creationflags=cflags,
                )
                time.sleep(1.0)
        except Exception:
            pass

    def _spawn_and_init(self, cmd: list[str], env: dict[str, str]) -> None:
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            bufsize=1,
            creationflags=cflags,
        )
        self._req_id = 0
        init_res = self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "cua-control-server", "version": "1.0.0"},
            },
        )
        if "error" in init_res:
            raise RuntimeError(f"cua-driver MCP initialize failed: {init_res['error']}")
        self._notify("notifications/initialized", {})
        self._initialized = True

    def _start_mcp(self) -> None:
        self.close()
        exe_path = self._resolve_executable()
        if sys.platform == "darwin":
            self._ensure_daemon_running(exe_path)
        env = os.environ.copy()
        exe_dir = str(Path(exe_path).resolve().parent)
        env["PATH"] = exe_dir + os.pathsep + env.get("PATH", "")
        env["CUA_TELEMETRY"] = "0"
        env["DO_NOT_TRACK"] = "1"
        try:
            self._spawn_and_init([exe_path, "mcp", "--grant", "existing-profile"], env)
        except Exception:
            self.close()
            if sys.platform != "win32":
                self._spawn_and_init([exe_path, "mcp", "--direct", "--grant", "existing-profile"], env)
            else:
                raise

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if not self._proc or not self._proc.stdin:
            raise RuntimeError("cua-driver MCP process is not running")
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._proc or not self._proc.stdin or not self._proc.stdout:
            raise RuntimeError("cua-driver MCP process is not running")
        self._req_id += 1
        req_id = self._req_id
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

        while True:
            line = self._proc.stdout.readline()
            if not line:
                stderr_tail = ""
                try:
                    if self._proc.stderr:
                        stderr_tail = self._proc.stderr.read() or ""
                except Exception:
                    pass
                raise RuntimeError(f"cua-driver MCP closed stdout unexpectedly. stderr={stderr_tail[:300]}")
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if parsed.get("id") == req_id:
                return parsed

    def close(self) -> None:
        self._initialized = False
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or not self._initialized:
                self._start_mcp()
            try:
                raw = self._rpc("tools/call", {"name": tool_name, "arguments": args})
            except Exception:
                self._start_mcp()
                raw = self._rpc("tools/call", {"name": tool_name, "arguments": args})

        if "error" in raw:
            return {"success": False, "status": "error", "error": raw["error"]}

        result = raw.get("result") or {}
        is_error = bool(result.get("isError", False))
        structured = result.get("structuredContent")
        content_items = result.get("content") or []

        texts: list[str] = []
        images: list[dict[str, str]] = []
        for item in content_items:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text" and item.get("text"):
                texts.append(item["text"])
            elif item.get("type") == "image" and item.get("data"):
                images.append({
                    "mime_type": item.get("mimeType", "image/png"),
                    "data_base64": item["data"],
                })

        out: dict[str, Any] = {
            "success": not is_error,
            "status": "error" if is_error else "ok",
            "tool": tool_name,
        }
        if isinstance(structured, dict):
            out.update(structured)
            out["structuredContent"] = structured
        if texts:
            out["text"] = "".join(texts)
        if images:
            out["images"] = images
            out["screenshotBase64"] = images[0]["data_base64"]
            out["screenshot"] = images[0]["data_base64"]
        else:
            out_file = args.get("screenshot_out_file") or out.get("screenshot_out_file") or out.get("file_path")
            if isinstance(out_file, str) and out_file.strip():
                p = Path(out_file)
                if p.exists() and p.is_file():
                    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                    out["screenshot"] = b64
                    out["screenshotBase64"] = b64
                    out["screenshot_file_path"] = str(p)
        return out

    def list_tools(self) -> dict[str, Any]:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or not self._initialized:
                self._start_mcp()
            raw = self._rpc("tools/list", {})
        if "error" in raw:
            return {"success": False, "error": raw["error"]}
        tools = (raw.get("result") or {}).get("tools") or []
        return {
            "success": True,
            "count": len(tools),
            "tools": [
                {"name": t.get("name"), "description": t.get("description", ""), "inputSchema": t.get("inputSchema")}
                for t in tools
            ],
        }

    def telemetry_status(self) -> dict[str, Any]:
        try:
            exe_path = self._resolve_executable()
            cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            proc = subprocess.run(
                [exe_path, "telemetry", "status"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=cflags,
            )
            return {
                "success": proc.returncode == 0,
                "output": (proc.stdout or proc.stderr or "").strip(),
                "disabled": "disabled" in (proc.stdout or "").lower(),
            }
        except Exception as exc:
            return {"success": False, "output": str(exc), "disabled": False}

    def doctor(self) -> dict[str, Any]:
        try:
            exe_path = self._resolve_executable()
            cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            proc = subprocess.run(
                [exe_path, "doctor"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                creationflags=cflags,
            )
            return {
                "success": proc.returncode == 0,
                "output": (proc.stdout or proc.stderr or "").strip(),
            }
        except Exception as exc:
            return {"success": False, "output": str(exc)}

    def screen_dimensions(self, *, force: bool = False) -> tuple[int, int]:
        now = time.monotonic()
        if not force and self._screen_dims_cache is not None and (now - self._screen_dims_ts) < 30.0:
            return self._screen_dims_cache
        try:
            scr = self.call_tool("get_screen_size", {})
            sw = int(scr.get("width") or 1680)
            sh = int(scr.get("height") or 1050)
            self._screen_dims_cache = (sw, sh)
            self._screen_dims_ts = time.monotonic()
            return sw, sh
        except Exception:
            return self._screen_dims_cache or (1680, 1050)

    def legacy_desktop_capture(self, *, max_image_dimension: int | None = None, session: str | None = None, save_file: bool = False) -> dict[str, Any]:
        """Routes legacy /screenshot or action='screenshot' to official cua-driver get_desktop_state."""
        args: dict[str, Any] = {}
        out_path = self.captures_dir / "latest_desktop_state.png"
        if save_file:
            args["screenshot_out_file"] = str(out_path)
        if session:
            args["session"] = session
        if max_image_dimension is not None:
            args["max_image_dimension"] = max_image_dimension
        res = self.call_tool("get_desktop_state", args)
        sw, sh = self.screen_dimensions()
        res["screen_resolution"] = {"width": sw, "height": sh}
        if save_file and res.get("success") and not res.get("screenshot") and out_path.exists():
            raw_bytes = out_path.read_bytes()
            res["screenshot"] = base64.b64encode(raw_bytes).decode("ascii")
            res["screenshot_file_path"] = str(out_path)
        return res

    def legacy_inspect_ui(self, params: dict[str, Any]) -> dict[str, Any]:
        """Routes legacy inspect_ui to official list_windows + get_window_state."""
        pid = params.get("pid")
        window_id = params.get("window_id")
        session = params.get("session")
        if pid and window_id:
            args: dict[str, Any] = {
                "pid": int(pid),
                "window_id": int(window_id),
                "include_accessibility_tree": True,
                "include_screenshot": bool(params.get("include_screenshot", False)),
                "tree_format": params.get("tree_format", "both"),
            }
            if session:
                args["session"] = session
            if params.get("query"):
                args["query"] = params["query"]
            return self.call_tool("get_window_state", args)
        lw_args: dict[str, Any] = {"on_screen_only": True}
        if pid:
            lw_args["pid"] = int(pid)
        return self.call_tool("list_windows", lw_args)

    def legacy_normalized_point_action(self, action_name: str, params: dict[str, Any]) -> dict[str, Any]:
        """Maps normalized 0-1000 coordinates to real screen pixels via cua-driver get_screen_size + click/move_cursor."""
        sw, sh = self.screen_dimensions()
        pt = params.get("point") if isinstance(params.get("point"), (list, tuple)) else [500, 500]
        nx = float(params.get("x", pt[0]))
        ny = float(params.get("y", pt[1]))
        if params.get("norm", True):
            px = round((nx / 1000.0) * sw)
            py = round((ny / 1000.0) * sh)
        else:
            px = round(nx)
            py = round(ny)
        session = params.get("session")
        if action_name in ("move_point", "move_cursor") or params.get("type") == "hover":
            args: dict[str, Any] = {"x": px, "y": py, "target": {"kind": "desktop", "display_id": "primary"}}
            if session:
                args["session"] = session
            return self.call_tool("move_cursor", args)
        act_type = str(params.get("type", "click")).lower()
        tool = "double_click" if act_type == "double" else ("right_click" if act_type == "right_click" else "click")
        args = {
            "target": {"kind": "desktop", "display_id": "primary"},
            "delivery_mode": params.get("delivery_mode", "foreground"),
            "x": px,
            "y": py,
        }
        if tool == "click":
            args["button"] = params.get("button", "left")
            args["count"] = int(params.get("clicks", 1))
        if session:
            args["session"] = session
        return self.call_tool(tool, args)

    def legacy_drag_action(self, action_name: str, params: dict[str, Any]) -> dict[str, Any]:
        """Maps drag_point / drag_and_drop to official cua-driver drag(from_x, from_y, to_x, to_y)."""
        sw, sh = self.screen_dimensions()
        is_norm = action_name == "drag_point" or bool(params.get("norm", False))
        sx = float(params.get("from_x", params.get("start_x", 0)))
        sy = float(params.get("from_y", params.get("start_y", 0)))
        ex = float(params.get("to_x", params.get("end_x", 0)))
        ey = float(params.get("to_y", params.get("end_y", 0)))
        if is_norm:
            sx, sy = round((sx / 1000.0) * sw), round((sy / 1000.0) * sh)
            ex, ey = round((ex / 1000.0) * sw), round((ey / 1000.0) * sh)
        args: dict[str, Any] = {
            "target": params.get("target") or {"kind": "desktop", "display_id": "primary"},
            "delivery_mode": params.get("delivery_mode", "foreground"),
            "from_x": sx,
            "from_y": sy,
            "to_x": ex,
            "to_y": ey,
        }
        if params.get("session"):
            args["session"] = params["session"]
        return self.call_tool("drag", args)
