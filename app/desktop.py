# -*- coding: utf-8 -*-
"""Cross-platform (Windows + macOS) native glassmorphic Desktop UI launcher for Gemini Control."""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import requests

from .cloud_relay import extract_cookie_header_from_webview, normalize_server_url, probe_server_health, watch_account_switch, watch_webview_auth
from .config import configure_system_ssl, get_app_base_dir, load_config, resolve_app_asset, save_config

configure_system_ssl()
from .server import start_embedded_server

DEFAULT_TEMPLATE_STUDIO_URL = "https://ai.studio/apps/2e9a19fa-43b5-4765-8f32-3cb74f5c9aaf"


def _configure_webview2_permissions(win: Any, allow_accel: bool = True) -> None:
    """Auto-allow WebView2 microphone permission and keep standard keyboard shortcuts enabled."""
    if sys.platform != "win32" or win is None:
        return

    def _apply_on_ui() -> None:
        try:
            native = getattr(win, "native", None)
            browser = getattr(native, "browser", None) if native is not None else None
            wv = getattr(browser, "webview", None) if browser is not None else None
            if wv is None:
                return

            def _do_hook() -> None:
                try:
                    core = getattr(wv, "CoreWebView2", None)
                    if core is None:
                        return
                    if allow_accel:
                        try:
                            core.Settings.AreBrowserAcceleratorKeysEnabled = True
                        except Exception:
                            pass
                    if not getattr(win, "_gc_perm_hooked", False):
                        from Microsoft.Web.WebView2.Core import (  # type: ignore
                            CoreWebView2PermissionKind,
                            CoreWebView2PermissionState,
                        )

                        def _on_perm(sender: Any, args: Any) -> None:
                            try:
                                if args.PermissionKind == CoreWebView2PermissionKind.Microphone:
                                    args.State = CoreWebView2PermissionState.Allow
                                    args.Handled = True
                            except Exception:
                                pass

                        core.PermissionRequested += _on_perm
                        setattr(win, "_gc_perm_hooked", True)
                except Exception:
                    pass

            if getattr(wv, "IsDisposed", False):
                return
            if getattr(wv, "InvokeRequired", False):
                from System import Action  # type: ignore
                wv.BeginInvoke(Action(_do_hook))
            else:
                _do_hook()
        except Exception:
            pass

    try:
        win.events.loaded += lambda *_: _apply_on_ui()
    except Exception:
        pass
    threading.Thread(target=lambda: (time.sleep(1.1), _apply_on_ui()), daemon=True).start()


_WEBVIEW_CREATE_LOCK = threading.Lock()
_ROBOT_ICON_CACHE: dict[str, Any] = {}


def _resolve_robot_icon_obj(base_dir: Path | str | None = None) -> Any:
    if sys.platform != "win32":
        return None
    try:
        from System.Drawing import Bitmap, Icon  # type: ignore

        ico_path = resolve_app_asset("robot_icon.ico", base_dir)
        if ico_path.exists():
            key = str(ico_path.resolve())
            cached = _ROBOT_ICON_CACHE.get(key)
            if cached is not None:
                return cached
            icon_obj = Icon(key)
            _ROBOT_ICON_CACHE[key] = icon_obj
            return icon_obj
        png_path = resolve_app_asset("gemini_robot.png", base_dir)
        if png_path.exists():
            key = str(png_path.resolve())
            cached = _ROBOT_ICON_CACHE.get(key)
            if cached is not None:
                return cached
            bmp = Bitmap(key)
            icon_obj = Icon.FromHandle(bmp.GetHicon())
            _ROBOT_ICON_CACHE[key] = icon_obj
            return icon_obj
    except Exception:
        return None
    return None


def _apply_win32_window_icon(win: Any, base_dir: Path | str | None = None) -> None:
    if sys.platform != "win32" or win is None:
        return

    def _apply() -> None:
        try:
            import ctypes
            from System import Action  # type: ignore

            native = getattr(win, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return
            icon_obj = _resolve_robot_icon_obj(base_dir)
            if icon_obj is None:
                return

            def _do_set() -> None:
                try:
                    if getattr(native, "IsDisposed", False):
                        return
                    native.Icon = icon_obj
                    native.ShowIcon = True
                    hwnd = int(native.Handle.ToInt64())
                    hicon = int(icon_obj.Handle.ToInt64())
                    ctypes.windll.user32.SendMessageW(hwnd, 0x0080, 0, hicon)
                    ctypes.windll.user32.SendMessageW(hwnd, 0x0080, 1, hicon)
                except Exception:
                    pass

            if getattr(native, "InvokeRequired", False):
                native.BeginInvoke(Action(_do_set))
            else:
                _do_set()
        except Exception:
            pass

    _apply()
    try:
        if not getattr(win, "_gc_icon_hooked", False):
            setattr(win, "_gc_icon_hooked", True)
            win.events.loaded += lambda *_: _apply()
            win.events.shown += lambda *_: _apply()
    except Exception:
        pass
    threading.Thread(target=lambda: (time.sleep(0.45), _apply()), daemon=True).start()


def _normalize_profile_dir_str(profile_dir: Path | str | None) -> str:
    raw = str(profile_dir or "").strip()
    if not raw:
        return ""
    try:
        return str(Path(raw).resolve())
    except Exception:
        return raw


def _attach_window_closed_event(win: Any) -> threading.Event:
    closed_ev = threading.Event()
    if win is not None:
        try:
            ev = getattr(getattr(win, "events", None), "closed", None)
            if ev is not None:
                ev += lambda *_: closed_ev.set()
        except Exception:
            pass
    return closed_ev


def _destroy_win_safe(win: Any) -> None:
    if win is None:
        return
    if sys.platform == "win32":
        try:
            native = getattr(win, "native", None)
            if native is not None and not getattr(native, "IsDisposed", False):
                from System import Action  # type: ignore

                def _do_close() -> None:
                    try:
                        if not getattr(native, "IsDisposed", False):
                            native.Close()
                    except Exception:
                        pass

                if getattr(native, "InvokeRequired", False):
                    native.BeginInvoke(Action(_do_close))
                else:
                    _do_close()
                return
        except Exception:
            pass
    try:
        win.destroy()
    except Exception:
        pass


def _safe_win_eval_js(
    win: Any,
    script: str,
    timeout: float = 2.5,
    closed_ev: threading.Event | None = None,
) -> Any:
    if win is None or (closed_ev is not None and closed_ev.is_set()):
        return None
    if sys.platform == "win32":
        try:
            native = getattr(win, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return None
            if not getattr(native, "InvokeRequired", False):
                return None
            from System import Action, String  # type: ignore
            from System.Threading.Tasks import Task, TaskScheduler  # type: ignore

            done_ev = threading.Event()
            holder: dict[str, Any] = {"val": None}

            def _on_done(task: Any) -> None:
                try:
                    raw = str(task.Result) if task.Result is not None else ""
                    holder["val"] = json.loads(raw) if raw else None
                except Exception:
                    holder["val"] = None
                finally:
                    done_ev.set()

            def _start() -> None:
                try:
                    if getattr(native, "IsDisposed", False):
                        done_ev.set()
                        return
                    browser = getattr(native, "browser", None)
                    wv = getattr(browser, "webview", None) if browser is not None else None
                    core = getattr(wv, "CoreWebView2", None) if wv is not None else None
                    if core is None:
                        done_ev.set()
                        return
                    ui_sched = None
                    try:
                        ui_sched = TaskScheduler.FromCurrentSynchronizationContext()
                    except Exception:
                        ui_sched = None
                    t = core.ExecuteScriptAsync(script)
                    cb = Action[Task[String]](_on_done)
                    if ui_sched is not None:
                        t.ContinueWith(cb, ui_sched)
                    else:
                        t.ContinueWith(cb)
                except Exception:
                    done_ev.set()

            native.BeginInvoke(Action(_start))
            end_ts = time.time() + max(0.2, timeout)
            while not done_ev.is_set():
                if closed_ev is not None and closed_ev.is_set():
                    return None
                rem = end_ts - time.time()
                if rem <= 0:
                    break
                done_ev.wait(timeout=min(0.15, rem))
            return holder["val"]
        except Exception:
            return None
    try:
        return win.evaluate_js(script)
    except Exception:
        return None


def _safe_win_get_cookies(
    win: Any,
    query_url: str = "",
    timeout: float = 2.5,
    closed_ev: threading.Event | None = None,
) -> list[dict[str, str]]:
    if win is None or (closed_ev is not None and closed_ev.is_set()):
        return []
    if sys.platform == "win32":
        try:
            native = getattr(win, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return []
            if not getattr(native, "InvokeRequired", False):
                return []
            from System import Action  # type: ignore
            from System.Threading.Tasks import Task, TaskScheduler  # type: ignore

            done_ev = threading.Event()
            holder: dict[str, list[dict[str, str]]] = {"cookies": []}

            def _start_get() -> None:
                try:
                    if getattr(native, "IsDisposed", False):
                        done_ev.set()
                        return
                    browser = getattr(native, "browser", None)
                    wv = getattr(browser, "webview", None) if browser is not None else None
                    core = getattr(wv, "CoreWebView2", None) if wv is not None else None
                    cm = getattr(core, "CookieManager", None) if core is not None else None
                    if cm is None:
                        done_ev.set()
                        return
                    target = query_url or str(getattr(browser, "url", "") or "")
                    try:
                        ui_sched = TaskScheduler.FromCurrentSynchronizationContext()
                    except Exception:
                        ui_sched = None

                    def _parse_on_ui(raw_list: list[Any]) -> None:
                        try:
                            out: list[dict[str, str]] = []
                            for c in raw_list:
                                n = str(getattr(c, "Name", "") or "")
                                v = str(getattr(c, "Value", "") or "")
                                if n:
                                    out.append({"name": n, "value": v})
                            holder["cookies"] = out
                        except Exception:
                            pass
                        finally:
                            done_ev.set()

                    def _on_cookies(t: Any) -> None:
                        try:
                            exc_t = getattr(t, "Exception", None)
                            if exc_t is not None:
                                done_ev.set()
                                return
                            res = getattr(t, "Result", None)
                            if res is None:
                                try:
                                    prop = t.GetType().GetProperty("Result")
                                    if prop is not None:
                                        res = prop.GetValue(t, None)
                                except Exception:
                                    pass
                            raw_list = list(res) if res is not None else []
                            if getattr(native, "IsDisposed", False):
                                done_ev.set()
                                return
                            if getattr(native, "InvokeRequired", False):
                                native.BeginInvoke(Action(lambda: _parse_on_ui(raw_list)))
                            else:
                                _parse_on_ui(raw_list)
                        except Exception:
                            done_ev.set()

                    task = cm.GetCookiesAsync(target)
                    cb = Action[Task](_on_cookies)
                    if ui_sched is not None:
                        task.ContinueWith(cb, ui_sched)
                    else:
                        task.ContinueWith(cb)
                except Exception:
                    done_ev.set()

            native.BeginInvoke(Action(_start_get))
            end_ts = time.time() + max(0.2, timeout)
            while not done_ev.is_set():
                if closed_ev is not None and closed_ev.is_set():
                    return []
                rem = end_ts - time.time()
                if rem <= 0:
                    break
                done_ev.wait(timeout=min(0.15, rem))
            return holder["cookies"]
        except Exception:
            return []
    try:
        raw_c = win.get_cookies() or []
        return raw_c if isinstance(raw_c, list) else []
    except Exception:
        return []


def _create_webview_window_with_profile(profile_dir: Path | str | None, title: str, **kwargs: Any) -> Any:
    import webview  # type: ignore

    norm_dir = _normalize_profile_dir_str(profile_dir)
    if norm_dir:
        Path(norm_dir).mkdir(parents=True, exist_ok=True)

    win = None
    with _WEBVIEW_CREATE_LOCK:
        wf_mod = None
        prev_cache = None
        if sys.platform == "win32" and norm_dir:
            try:
                import webview.platforms.winforms as wf_mod  # type: ignore
                prev_cache = getattr(wf_mod, "cache_dir", None)
                wf_mod.cache_dir = norm_dir
            except Exception:
                wf_mod = None
        try:
            win = webview.create_window(title, **kwargs)
        finally:
            if wf_mod is not None and prev_cache is not None:
                try:
                    wf_mod.cache_dir = prev_cache
                except Exception:
                    pass
    _apply_win32_window_icon(win)
    return win


class WindowApi:
    """Exposed to window.pywebview.api inside app/ui/index.html."""

    def __init__(self, port: int = 9988) -> None:
        self._window: Any = None
        self._port = port
        self._runtime: Any = None
        self._auth_lock = threading.Lock()
        self._auth_window: Any = None
        self._bg_chat_lock = threading.Lock()
        self._bg_chat_window: Any = None
        self._allow_bg_destroy: bool = False
        self._split_lock = threading.RLock()
        self._split_views: dict[str, dict[str, Any]] = {}
        self._split_tabs: dict[str, list[dict[str, Any]]] = {}
        self._split_active_tab: dict[str, str] = {}
        self._split_tab_seq: int = 0
        self._split_active_account_id: str = ""
        self._split_docked: bool = False
        self._split_rect: tuple[float, float, float, float, float, float] | None = None
        self._split_pending_nav_url: str = ""
        self._split_hooked: bool = False
        self._split_cloud_auth_gen: int = 0
        self._cloud_auth_done_seq: int = 0
        self._split_auth_mode: bool = False
        self._split_auth_origin: str = ""
        self._split_auth_acc_id: str = ""
        self._chat_lock = threading.RLock()
        self._chat_views: dict[str, dict[str, Any]] = {}
        self._chat_active_account_id: str = ""
        self._chat_docked: bool = False
        self._chat_rect: tuple[float, float, float, float, float, float] | None = None
        self._chat_pending_nav_url: str = ""
        self._chat_hooked: bool = False
        self._translate_thoughts_enabled: bool = True
        self._voice_hotkey_enabled: bool = True
        self._voice_hotkey_key: str = "ctrl_double"
        self._voice_send_delay_ms: int = 1500
        self._voice_hotkey_global: bool = True
        self._voice_trigger_lock = threading.Lock()
        self._voice_hook_lock = threading.Lock()
        self._voice_last_trigger_ts: float = 0.0
        self._voice_hook_stop = threading.Event()
        self._voice_hook_thread: threading.Thread | None = None
        self._voice_pill_form: Any = None
        self._voice_pill_label: Any = None
        self._voice_pill_timer: Any = None
        self._voice_pill_meta: dict[str, Any] = {
            "phase": "hidden",
            "text": "",
            "state": "",
            "target_y": 0,
            "hide_y": -40,
            "cur_y": -40.0,
            "hold_until": 0.0,
            "anim_start": 0.0,
            "w": 132,
            "h": 32,
            "x": 0,
            "scale": 1.0,
            "btn_rect": None,
            "btn_hover": False,
            "last_click": 0.0,
            "dot_tick": 0,
            "txt_rect": None,
            "dots_right": 0,
        }
        self._tr_lock = threading.Lock()
        self._tr_cache: dict[str, str] = {}
        self._notify_lock = threading.Lock()
        self._notified_conf_ids: set[str] = set()
        self._focus_prompt_lock = threading.Lock()
        self._toast_reg_lock = threading.Lock()
        self._toast_reg_done: bool = False
        self._task_notify_lock = threading.Lock()
        self._last_task_notify_ts: float = 0.0
        self._last_task_notify_sig: str = ""
        self._tray_icon: Any = None
        self._tray_menu: Any = None
        self._tray_hooks_attached: bool = False
        self._minimize_to_tray: bool = True
        self._is_onboarding_mode: bool = False
        self._google_login_done_seq: int = 0
        self._google_login_gen: int = 0
        self._google_login_result: dict[str, Any] = {}
        self._force_exit: bool = False
        self._tray_op_lock = threading.Lock()
        self._hiding_to_tray: bool = False
        self._last_tray_restore_ts: float = 0.0
        self._dark_theme: bool = False
        self._embedded_refs: Any = None
        self._single_instance_mutex: Any = None
        self._exiting_lock = threading.Lock()
        self._exiting_done: bool = False
        self._provision_lock = threading.RLock()
        self._provision_jobs: dict[str, dict[str, Any]] = {}
        self._wv2_init_queues: dict[str, dict[str, Any]] = {}
        self._split_bounds_pending: bool = False
        self._chat_bounds_pending: bool = False
        self._resize_lock = threading.Lock()
        self._resize_active: bool = False
        self._saved_normal_bounds: Any = None
        self._resize_wndproc_ref: Any = None
        self._resize_wndproc_orig: Any = None
        self._resize_hook_hwnd: int = 0
        self._agent_guard_lock = threading.RLock()
        self._agent_tracked_pids: set[int] = set()
        self._agent_tracked_hwnds: set[int] = set()
        self._agent_before_hwnds: set[int] = set()
        self._agent_before_pids: set[int] = set()
        self._agent_guard_prev_fg: int = 0
        self._agent_guard_discover_until: float = 0.0
        self._agent_guard_active_until: float = 0.0
        self._agent_guard_inflight: int = 0
        self._agent_guard_last_input_tick: int = 0
        self._agent_guard_yielded_hwnds: set[int] = set()
        self._agent_user_claimed_hwnds: set[int] = set()
        self._agent_claimed_focus_watch_hwnds: set[int] = set()
        self._agent_launched_pids: set[int] = set()
        self._agent_launched_hwnds: set[int] = set()
        self._agent_last_disarm_ts: float = 0.0
        self._agent_guard_is_launch: bool = False
        self._agent_guard_last_restore_ts: float = 0.0
        self._agent_guard_restore_count: int = 0
        self._agent_guard_last_push_ts: dict[int, float] = {}
        self._agent_guard_user_switch_until: float = 0.0
        self._agent_guard_thread: threading.Thread | None = None

    def _guard_log(self, msg: str) -> None:
        try:
            rt = getattr(self, "_runtime", None)
            if rt is not None and hasattr(rt, "log"):
                rt.log(f"[BG-GUARD] {msg}")
        except Exception:
            pass

    def attach(self, window: Any) -> None:
        self._window = window

    def attach_embedded(self, embedded: Any) -> None:
        self._embedded_refs = embedded

    def set_mutex_handle(self, handle: Any) -> None:
        self._single_instance_mutex = handle

    def _get_base_dir(self) -> Path | None:
        try:
            if self._runtime is not None and getattr(self._runtime, "cfg", None) is not None:
                return getattr(self._runtime.cfg, "base_dir", None)
        except Exception:
            pass
        return None

    def set_minimize_to_tray(self, enabled: bool) -> None:
        self._minimize_to_tray = bool(enabled)

    def attach_runtime(self, runtime: Any) -> None:
        self._runtime = runtime
        try:
            self._minimize_to_tray = bool(getattr(runtime.cfg, "minimize_to_tray", True))
        except Exception:
            pass
        try:
            self.set_voice_hotkey_config(
                enabled=bool(getattr(runtime.cfg, "voice_hotkey_enabled", True)),
                key=str(getattr(runtime.cfg, "voice_hotkey_key", "ctrl_double") or "ctrl_double"),
                delay_ms=int(getattr(runtime.cfg, "voice_send_delay_ms", 1500) or 1500),
                global_mode=bool(getattr(runtime.cfg, "voice_hotkey_global", False)),
            )
        except Exception:
            pass
        try:
            setattr(runtime, "desktop_api", self)
        except Exception:
            pass
        try:
            runtime.accounts.set_window_factory(self.create_account_window)
        except Exception:
            pass
        try:
            runtime.register_confirmation_callback(self.notify_confirmation_required)
        except Exception:
            pass
        try:
            if hasattr(runtime, "register_confirmation_resolved_callback"):
                runtime.register_confirmation_resolved_callback(self.dismiss_confirmation_notification)
        except Exception:
            pass

    def _ensure_tray_icon_ui(self) -> Any:
        if sys.platform != "win32":
            return None
        from System.Drawing import SystemIcons  # type: ignore
        from System.Windows.Forms import ContextMenuStrip, MouseButtons, NotifyIcon, RightToLeft, ToolStripMenuItem, ToolStripSeparator  # type: ignore

        if self._tray_icon is not None:
            return self._tray_icon

        ni = NotifyIcon()
        icon_obj = _resolve_robot_icon_obj(self._get_base_dir())
        ni.Icon = icon_obj or SystemIcons.Shield
        ni.Text = "Gemini Control"

        menu = ContextMenuStrip()
        try:
            menu.RightToLeft = RightToLeft.Yes
        except Exception:
            pass
        item_open = ToolStripMenuItem("פתח את Gemini Control")
        item_open.Click += lambda _s=None, _e=None: self.restore_from_tray()
        item_exit = ToolStripMenuItem("יציאה מהתוכנה")
        item_exit.Click += lambda _s=None, _e=None: threading.Thread(
            target=self.exit_app, daemon=True, name="tray-exit"
        ).start()
        menu.Items.Add(item_open)
        menu.Items.Add(ToolStripSeparator())
        menu.Items.Add(item_exit)
        ni.ContextMenuStrip = menu

        def _on_mouse_click(_s: Any = None, args: Any = None) -> None:
            try:
                if args is None or args.Button == MouseButtons.Left:
                    self.restore_from_tray()
            except Exception:
                self.restore_from_tray()

        ni.MouseClick += _on_mouse_click
        ni.DoubleClick += lambda _s=None, _e=None: self.restore_from_tray()
        ni.BalloonTipClicked += lambda _s=None, _e=None: self.restore_from_tray()
        ni.Visible = True
        self._tray_menu = menu
        self._tray_icon = ni
        return ni

    def setup_window_tray_hooks(self) -> None:
        if sys.platform != "win32" or self._window is None:
            return
        if self._tray_hooks_attached:
            return

        def _try_attach_native() -> bool:
            try:
                from System import Action  # type: ignore
                from System.Windows.Forms import Cursors, FormWindowState, MouseButtons  # type: ignore

                native = getattr(self._window, "native", None)
                if native is None or getattr(native, "IsDisposed", False):
                    return False

                def _sync_max_bounds() -> None:
                    try:
                        from System.Drawing import Rectangle  # type: ignore
                        from System.Windows.Forms import Screen  # type: ignore

                        scr = Screen.FromControl(native)
                        wa = scr.WorkingArea
                        sb = scr.Bounds
                        target_rect = Rectangle(
                            int(wa.X - sb.X),
                            int(wa.Y - sb.Y),
                            int(wa.Width),
                            int(wa.Height),
                        )
                        if native.MaximizedBounds != target_rect:
                            native.MaximizedBounds = target_rect
                    except Exception as exc:
                        self._log_ui(f"window _sync_max_bounds error: {exc}")

                def _sync_resize_padding() -> None:
                    try:
                        from System.Drawing import ColorTranslator  # type: ignore
                        from System.Windows.Forms import Padding  # type: ignore
                        if getattr(native, "IsDisposed", False):
                            return
                        want_pad = 0 if (self._is_onboarding_mode or native.WindowState == FormWindowState.Maximized) else 5
                        if getattr(native.Padding, "Left", -1) != want_pad:
                            native.Padding = Padding(want_pad)
                        rim_hex = "#18181B" if getattr(self, "_dark_theme", False) else "#F4F4F5"
                        native.BackColor = ColorTranslator.FromHtml(rim_hex)
                    except Exception as exc:
                        self._log_ui(f"window _sync_resize_padding error: {exc}")

                def _edge_at_client(mx: int, my: int) -> str:
                    if self._is_onboarding_mode or native.WindowState == FormWindowState.Maximized:
                        return ""
                    cw = int(native.ClientSize.Width)
                    ch = int(native.ClientSize.Height)
                    b = 8
                    c = 14
                    left = mx < b
                    right = mx >= (cw - b)
                    top = my < b
                    bottom = my >= (ch - b)
                    c_left = mx < c
                    c_right = mx >= (cw - c)
                    c_top = my < c
                    c_bottom = my >= (ch - c)
                    if c_top and c_left and (top or left):
                        return "top-left"
                    if c_top and c_right and (top or right):
                        return "top-right"
                    if c_bottom and c_left and (bottom or left):
                        return "bottom-left"
                    if c_bottom and c_right and (bottom or right):
                        return "bottom-right"
                    if left:
                        return "left"
                    if right:
                        return "right"
                    if top:
                        return "top"
                    if bottom:
                        return "bottom"
                    return ""

                def _cursor_for_edge(edge_name: str) -> Any:
                    if edge_name in ("left", "right"):
                        return Cursors.SizeWE
                    if edge_name in ("top", "bottom"):
                        return Cursors.SizeNS
                    if edge_name in ("top-left", "bottom-right"):
                        return Cursors.SizeNWSE
                    if edge_name in ("top-right", "bottom-left"):
                        return Cursors.SizeNESW
                    return Cursors.Default

                def _do_hook() -> None:
                    _apply_win32_window_icon(self._window, self._get_base_dir())
                    _sync_max_bounds()
                    _sync_resize_padding()
                    try:
                        self._ensure_tray_icon_ui()
                    except Exception as exc:
                        self._log_ui(f"window tray init error: {exc}")
                    try:
                        def _on_rim_move(_s: Any = None, e: Any = None) -> None:
                            try:
                                if e is None or getattr(native, "IsDisposed", False):
                                    return
                                ed = _edge_at_client(int(e.X), int(e.Y))
                                cur = _cursor_for_edge(ed)
                                if native.Cursor != cur:
                                    native.Cursor = cur
                            except Exception:
                                pass

                        def _on_rim_down(_s: Any = None, e: Any = None) -> None:
                            try:
                                if e is None or getattr(native, "IsDisposed", False):
                                    return
                                if e.Button != MouseButtons.Left:
                                    return
                                ed = _edge_at_client(int(e.X), int(e.Y))
                                if ed:
                                    self.start_window_resize(ed)
                            except Exception as exc:
                                self._log_ui(f"window rim resize start error: {exc}")

                        native.MouseMove += _on_rim_move
                        native.MouseDown += _on_rim_down
                    except Exception as exc:
                        self._log_ui(f"window rim hook error: {exc}")
                    try:
                        def _on_resize(_s: Any = None, _e: Any = None) -> None:
                            _sync_max_bounds()
                            _sync_resize_padding()
                            try:
                                if (
                                    self._minimize_to_tray
                                    and not self._force_exit
                                    and not self._hiding_to_tray
                                    and not getattr(native, "IsDisposed", False)
                                    and getattr(native, "Visible", False)
                                    and native.WindowState == FormWindowState.Minimized
                                ):
                                    self.hide_to_tray()
                            except Exception:
                                pass

                        native.Resize += _on_resize
                    except Exception as exc:
                        self._log_ui(f"window resize hook error: {exc}")

                if getattr(native, "InvokeRequired", False):
                    native.BeginInvoke(Action(_do_hook))
                else:
                    _do_hook()
                self._tray_hooks_attached = True
                return True
            except Exception as exc:
                self._log_ui(f"setup_window_tray_hooks error: {exc}")
                return False

        def _on_main_closing() -> bool:
            if self._minimize_to_tray and not self._force_exit:
                self.hide_to_tray()
                return False
            self._force_exit = True
            self._allow_bg_destroy = True
            return True

        try:
            self._window.events.closing += _on_main_closing
        except Exception:
            pass
        try:
            self._window.events.shown += lambda *_: _try_attach_native()
        except Exception:
            pass

        if _try_attach_native():
            return

        def _wait_and_attach() -> None:
            for _ in range(80):
                if self._tray_hooks_attached or self._force_exit or self._window is None:
                    return
                if _try_attach_native():
                    return
                time.sleep(0.1)

        threading.Thread(target=_wait_and_attach, daemon=True, name="tray-hooks-wait").start()

    def hide_to_tray(self) -> dict[str, Any]:
        if sys.platform != "win32" or self._window is None:
            if self._window is not None:
                try:
                    self._window.minimize()
                except Exception:
                    pass
            return {"success": True, "hidden": False}
        try:
            from System import Action  # type: ignore
            from System.Windows.Forms import FormWindowState  # type: ignore

            native = getattr(self._window, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return {"success": False}

            def _do_hide() -> None:
                self._hiding_to_tray = True
                try:
                    self._ensure_tray_icon_ui()
                    if not getattr(native, "IsDisposed", False):
                        # Never mutate ShowInTaskbar on a live Form: RecreateHandle() deadlocks child WebView2 controls.
                        if native.WindowState == FormWindowState.Minimized:
                            native.WindowState = FormWindowState.Normal
                        native.Hide()
                except Exception:
                    pass
                finally:
                    self._hiding_to_tray = False

            if getattr(native, "IsHandleCreated", True):
                native.BeginInvoke(Action(_do_hide))
            else:
                _do_hide()
            return {"success": True, "hidden": True}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def restore_from_tray(self) -> dict[str, Any]:
        if self._window is None:
            return {"success": False, "error": "החלון אינו זמין"}
        if sys.platform != "win32":
            self._bring_win_front(self._window)
            return {"success": True}
        now = time.time()
        with self._tray_op_lock:
            if (now - self._last_tray_restore_ts) < 0.35:
                return {"success": True, "debounced": True}
            self._last_tray_restore_ts = now
        try:
            import ctypes
            from System import Action  # type: ignore
            from System.Windows.Forms import FormWindowState  # type: ignore

            native = getattr(self._window, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return {"success": False}

            def _do_restore() -> None:
                try:
                    if getattr(native, "IsDisposed", False):
                        return
                    self._hiding_to_tray = False
                    if native.WindowState == FormWindowState.Minimized:
                        native.WindowState = FormWindowState.Normal
                    native.Visible = True
                    native.Show()
                    native.BringToFront()
                    native.Activate()
                    hwnd = int(native.Handle.ToInt64())
                    u32 = ctypes.windll.user32
                    u32.ShowWindow(hwnd, 9)
                    u32.SetForegroundWindow(hwnd)
                    native.PerformLayout()
                    native.Refresh()
                except Exception:
                    pass

            if getattr(native, "InvokeRequired", False):
                native.BeginInvoke(Action(_do_restore))
            else:
                _do_restore()

            def _resync_after_restore() -> None:
                time.sleep(0.09)
                try:
                    self._sync_chat_bounds()
                    if self._split_docked:
                        self._sync_split_bounds()
                except Exception:
                    pass
                self._eval_main_js_async("window.syncDockedChatRect && window.syncDockedChatRect(true);")

            threading.Thread(target=_resync_after_restore, daemon=True, name="tray-resync").start()
            return {"success": True}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    _TOAST_AUMID = "GeminiControl.Desktop"
    _TOAST_GROUP = "gc-confirm"

    def _ensure_toast_shell_registration(self) -> str:
        if sys.platform != "win32":
            return self._TOAST_AUMID
        with self._toast_reg_lock:
            if self._toast_reg_done:
                return self._TOAST_AUMID
            app_dir = get_app_base_dir()
            try:
                import winreg

                if getattr(sys, "frozen", False):
                    cmd_str = f'"{sys.executable}" --toast-uri "%1"'
                else:
                    exe_path = Path(sys.executable)
                    pyw = exe_path.with_name("pythonw.exe")
                    runner = str(pyw if pyw.exists() else exe_path)
                    launcher = Path(app_dir) / "launcher.py"
                    if not launcher.exists():
                        launcher = Path(__file__).resolve().parent.parent / "launcher.py"
                    if launcher.exists():
                        cmd_str = f'"{runner}" "{launcher}" --toast-uri "%1"'
                    else:
                        desktop_py = Path(__file__).resolve()
                        cmd_str = f'"{runner}" -c "import sys; sys.path.insert(0, r\'{app_dir}\'); from app.desktop import main; sys.exit(main())" --toast-uri "%1"'
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\gcontrol-toast") as k_root:
                    winreg.SetValueEx(k_root, "", 0, winreg.REG_SZ, "URL:Gemini Control Notification")
                    winreg.SetValueEx(k_root, "URL Protocol", 0, winreg.REG_SZ, "")
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\gcontrol-toast\shell\open\command") as k_cmd:
                    winreg.SetValueEx(k_cmd, "", 0, winreg.REG_SZ, cmd_str)
            except Exception:
                pass

            try:
                import pythoncom
                import win32com.client  # type: ignore
                from win32com.propsys import propsys, pscon  # type: ignore

                pythoncom.CoInitialize()
                lnk_path = os.path.join(
                    os.environ.get("APPDATA", ""),
                    r"Microsoft\Windows\Start Menu\Programs\Gemini Control.lnk",
                )
                if lnk_path:
                    os.makedirs(os.path.dirname(lnk_path), exist_ok=True)
                    if not os.path.exists(lnk_path):
                        shell_obj = win32com.client.Dispatch("WScript.Shell")
                        sc = shell_obj.CreateShortCut(lnk_path)
                        if getattr(sys, "frozen", False):
                            sc.TargetPath = sys.executable
                            sc.Arguments = f"--port {self._port}"
                        else:
                            exe_path = Path(sys.executable)
                            pyw = exe_path.with_name("pythonw.exe")
                            sc.TargetPath = str(pyw if pyw.exists() else exe_path)
                            launcher = Path(app_dir) / "launcher.py"
                            sc.Arguments = f'"{launcher}" --port {self._port}' if launcher.exists() else f"-m app.desktop --port {self._port}"
                        sc.WorkingDirectory = str(app_dir)
                        ico = resolve_app_asset("robot_icon.ico", app_dir)
                        if ico is not None and ico.exists():
                            sc.IconLocation = f"{ico},0"
                        sc.Save()
                    store = propsys.SHGetPropertyStoreFromParsingName(lnk_path, None, 2, propsys.IID_IPropertyStore)
                    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(self._TOAST_AUMID, pythoncom.VT_LPWSTR))
                    store.Commit()
            except Exception:
                pass

            self._toast_reg_done = True
            return self._TOAST_AUMID

    @staticmethod
    def _escape_xml_text(txt: str) -> str:
        return (
            str(txt or "")
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&apos;")
        )

    def dismiss_confirmation_notification(self, confirmation_id: str, _confirmed: bool = False) -> None:
        if sys.platform != "win32":
            return
        cid = str(confirmation_id or "").strip()
        if not cid:
            return
        tag = cid[:16]
        aumid = self._TOAST_AUMID

        def _remove() -> None:
            try:
                import base64

                ps = "\n".join([
                    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null",
                    f"try {{ [Windows.UI.Notifications.ToastNotificationManager]::History.Remove('{tag}', '{self._TOAST_GROUP}', '{aumid}') }} catch {{}}",
                ])
                enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
                subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass

        threading.Thread(target=_remove, daemon=True, name="win-toast-rm").start()
        try:
            self._eval_main_js_async("if (typeof refreshState === 'function') refreshState();")
        except Exception:
            pass

    def _show_actionable_windows_toast(self, *, cid: str, title: str, body: str) -> bool:
        if sys.platform != "win32" or not cid:
            return False
        try:
            import base64

            aumid = self._ensure_toast_shell_registration()
            tag = cid[:16]
            approve_uri = f"gcontrol-toast://confirm?id={urllib.parse.quote(cid)}&confirmed=1&port={int(self._port)}"
            deny_uri = f"gcontrol-toast://confirm?id={urllib.parse.quote(cid)}&confirmed=0&port={int(self._port)}"
            open_uri = f"gcontrol-toast://open?port={int(self._port)}"
            base_dir = self._get_base_dir() or get_app_base_dir()
            logo_tag = ""
            try:
                logo_path = resolve_app_asset("gemini_robot.png", base_dir)
                if logo_path is not None and logo_path.exists():
                    logo_uri = logo_path.resolve().as_uri()
                    logo_tag = f'<image placement="appLogoOverride" hint-crop="circle" src="{self._escape_xml_text(logo_uri)}"/>'
            except Exception:
                logo_tag = ""

            toast_xml = (
                f'<toast launch="{self._escape_xml_text(open_uri)}" activationType="protocol" scenario="reminder">'
                f'<visual><binding template="ToastGeneric">'
                f"<text>{self._escape_xml_text(title)}</text>"
                f"<text>{self._escape_xml_text(body)}</text>"
                f"{logo_tag}"
                f"</binding></visual>"
                f"<actions>"
                f'<action content="אשר" arguments="{self._escape_xml_text(approve_uri)}" activationType="protocol"/>'
                f'<action content="דחה" arguments="{self._escape_xml_text(deny_uri)}" activationType="protocol"/>'
                f"</actions>"
                f"</toast>"
            )
            xml_b64 = base64.b64encode(toast_xml.encode("utf-8")).decode("ascii")
            ps = "\n".join([
                "$ErrorActionPreference = 'Stop'",
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null",
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null",
                f"$xmlStr = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{xml_b64}'))",
                "$xml = [Windows.Data.Xml.Dom.XmlDocument]::new()",
                "$xml.LoadXml($xmlStr)",
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)",
                f"$toast.Tag = '{tag}'",
                f"$toast.Group = '{self._TOAST_GROUP}'",
                f"$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{aumid}')",
                "if ($null -eq $notifier) { exit 2 }",
                "$notifier.Show($toast)",
            ])
            enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
            res = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=12,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return res.returncode == 0
        except Exception:
            return False

    def notify_confirmation_required(self, conf: dict[str, Any]) -> None:
        if sys.platform != "win32" or not isinstance(conf, dict):
            return
        cid = str(conf.get("confirmation_id") or "").strip()
        if cid:
            with self._notify_lock:
                if cid in self._notified_conf_ids:
                    return
                self._notified_conf_ids.add(cid)
                if len(self._notified_conf_ids) > 200:
                    self._notified_conf_ids.clear()
                    self._notified_conf_ids.add(cid)
        kind = str(conf.get("kind") or "safe_mode").strip().lower()
        tool_name = str(conf.get("tool_name") or "פעולה").strip()
        hint = str(conf.get("hint") or "").strip()
        if kind == "focus_steal":
            title = "Gemini Control - אישור מעבר לחזית (פוקוס)"
        elif kind == "browser_consent":
            title = "Gemini Control - הדפדפן ממתין לאישור חיבור"
        else:
            title = "Gemini Control - נדרש אישור במצב בטוח"
        body = f"כלי: {tool_name}" + (f"\n{hint[:200]}" if hint else "\nלחץ אשר או דחה.")
        try:
            self._eval_main_js_async("if (typeof refreshState === 'function') refreshState();")
        except Exception:
            pass

        def _show_on_ui() -> None:
            shown_toast = False
            try:
                shown_toast = self._show_actionable_windows_toast(cid=cid, title=title, body=body)
            except Exception:
                shown_toast = False
            if shown_toast:
                return
            try:
                from System import Action  # type: ignore
                from System.Windows.Forms import Application, ToolTipIcon  # type: ignore

                native = getattr(self._window, "native", None) if self._window is not None else None

                def _exec_ui() -> None:
                    try:
                        ni = self._ensure_tray_icon_ui()
                        if ni is not None:
                            ni.Visible = True
                            Application.DoEvents()
                            ni.ShowBalloonTip(8000, title, body[:240], ToolTipIcon.Warning)
                    except Exception:
                        pass

                if native is not None and getattr(native, "InvokeRequired", False):
                    native.BeginInvoke(Action(_exec_ui))
                else:
                    _exec_ui()
            except Exception:
                pass

        threading.Thread(target=_show_on_ui, daemon=True, name="win-toast").start()

    @staticmethod
    def _win32_messagebox(title: str, body: str, *, yes_no: bool = False, icon: str = "info", default_no: bool = False, timeout_ms: int = 45000) -> int:
        if sys.platform != "win32":
            return 6 if not yes_no else 7
        import ctypes
        user32 = ctypes.windll.user32
        flags = 0x00000004 if yes_no else 0x00000000  # MB_YESNO : MB_OK
        if icon == "warning":
            flags |= 0x00000030
        elif icon == "error":
            flags |= 0x00000010
        elif icon == "question":
            flags |= 0x00000020
        else:
            flags |= 0x00000040
        if yes_no and default_no:
            flags |= 0x00000100  # MB_DEFBUTTON2 (safe default: No)
        flags |= 0x00040000 | 0x00010000 | 0x00080000 | 0x00100000  # TOPMOST | SETFOREGROUND | RIGHT | RTLREADING
        fn_timeout = getattr(user32, "MessageBoxTimeoutW", None)
        if fn_timeout is not None and int(timeout_ms) > 0:
            try:
                fn_timeout.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
                fn_timeout.restype = ctypes.c_int
                return int(fn_timeout(None, str(body), str(title), flags, 0, int(timeout_ms)))
            except Exception:
                pass
        fn_box = user32.MessageBoxW
        fn_box.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        fn_box.restype = ctypes.c_int
        return int(fn_box(None, str(body), str(title), flags))

    def prompt_focus_steal(self, _info: dict[str, Any]) -> bool:
        # Legacy entrypoint retained for backwards safety; focus-steal approvals run via unified PolicyEngine card + Windows Toast.
        return False

    def notify_task_completed(self, info: dict[str, Any]) -> None:
        if sys.platform != "win32" or not isinstance(info, dict):
            return
        summary_txt = str(info.get("summary") or "המשימה הסתיימה בהצלחה.").strip()
        details = str(info.get("details") or "").strip()
        status = str(info.get("status") or "success").strip().lower()
        source = str(info.get("source") or "task").strip()
        sig = f"{status}:{summary_txt[:80]}"
        now = time.time()
        with self._task_notify_lock:
            if (now - self._last_task_notify_ts) < 4.0 and self._last_task_notify_sig == sig:
                return
            self._last_task_notify_ts = now
            self._last_task_notify_sig = sig

        title = "Gemini Control - שגיאה בסיום משימה" if status == "error" else "Gemini Control - המשימה הושלמה"
        body = summary_txt[:350]
        if details:
            body += "\n\n" + details[:250]

        def _show_done() -> None:
            try:
                from System import Action  # type: ignore
                from System.Windows.Forms import Application, ToolTipIcon  # type: ignore
                native = getattr(self._window, "native", None) if self._window is not None else None
                def _tray_tip() -> None:
                    try:
                        ni = self._ensure_tray_icon_ui()
                        if ni is not None:
                            ni.Visible = True
                            Application.DoEvents()
                            ni.ShowBalloonTip(8000, title, body[:240], ToolTipIcon.Warning if status == "error" else ToolTipIcon.Info)
                    except Exception:
                        pass
                if native is not None and getattr(native, "InvokeRequired", False):
                    native.BeginInvoke(Action(_tray_tip))
                else:
                    _tray_tip()
            except Exception:
                pass

        threading.Thread(target=_show_done, daemon=True, name=f"win-done-{source}").start()

    # ------------------------------------------------------------------
    # Documented Win32 Agent Background Window Guard (agent windows only)
    # ------------------------------------------------------------------
    _IGNORED_BG_CLASSES = {
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "Progman",
        "WorkerW",
        "NotifyIconOverflowWindow",
        "tooltips_class32",
        "ForegroundStaging",
        "MultitaskingViewFrame",
        "TaskSwitcherWnd",
        "TaskListThumbnailWnd",
        "TopLevelWindowForOverflowXamlIsland",
        "Windows.UI.Core.CoreWindow",
        "Xaml_WindowedPopupClass",
        "XamlExplorerHostIslandWindow",
        "Windows.UI.Input.InputSite.WindowClass",
        "Shell_InputSwitchTopLevelWindow",
        "#32768",
        "SysShadow",
    }

    _SWITCH_UI_CLASSES = {
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "TaskListThumbnailWnd",
        "MultitaskingViewFrame",
        "TaskSwitcherWnd",
    }

    @staticmethod
    def _is_window_cloaked(hwnd: int) -> bool:
        if sys.platform != "win32" or not hwnd:
            return False
        try:
            import ctypes
            cloaked = ctypes.c_int(0)
            dwmapi = getattr(ctypes.windll, "dwmapi", None)
            if dwmapi is None:
                return False
            hr = dwmapi.DwmGetWindowAttribute(ctypes.c_void_p(int(hwnd)), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            return hr == 0 and int(cloaked.value or 0) != 0
        except Exception:
            return False

    @staticmethod
    def _is_cua_overlay_window(hwnd: int, cname: str, user32: Any) -> bool:
        if sys.platform != "win32" or not hwnd:
            return False
        try:
            ex_style = int(user32.GetWindowLongW(hwnd, -20) or 0)  # GWL_EXSTYLE
            # cua-driver cursor overlay is NOACTIVATE + TRANSPARENT layered full-screen window
            if (ex_style & 0x08000020) == 0x08000020:
                import ctypes
                tbuf = ctypes.create_unicode_buffer(64)
                user32.GetWindowTextW(hwnd, tbuf, 64)
                if str(tbuf.value or "").startswith("Cua.AgentCursorOverlay"):
                    return True
        except Exception:
            pass
        return False

    @classmethod
    def _is_valid_user_fg_row(cls, hwnd: int, pid: int, cname: str, area: int, user32: Any) -> bool:
        if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return False
        if cname in cls._IGNORED_BG_CLASSES or area < 1600:
            return False
        try:
            ex_style = int(user32.GetWindowLongW(hwnd, -20) or 0)  # GWL_EXSTYLE
            if ex_style & (0x00000080 | 0x08000000 | 0x00000020):  # TOOLWINDOW | NOACTIVATE | TRANSPARENT
                return False
        except Exception:
            pass
        if cls._is_cua_overlay_window(hwnd, cname, user32):
            return False
        if cls._is_window_cloaked(hwnd):
            return False
        return True

    @classmethod
    def _topmost_valid_user_hwnd(
        cls,
        rows: list[tuple[int, int, int, str, int]],
        *,
        excluded_hwnds: set[int],
        excluded_pids: set[int],
        user32: Any,
    ) -> int:
        for hwnd, pid, _owner, cname, area in rows:
            if hwnd in excluded_hwnds or (pid and pid in excluded_pids):
                continue
            if cls._is_valid_user_fg_row(hwnd, pid, cname, area, user32):
                return int(hwnd)
        return 0

    @staticmethod
    def _enum_visible_windows_ordered() -> tuple[int, list[tuple[int, int, int, str, int]]]:
        """Return (fg_hwnd, [(hwnd, pid, owner_hwnd, class_name, area)]) in Win32 Z-order (topmost first)."""
        if sys.platform != "win32":
            return 0, []
        import ctypes

        user32 = ctypes.windll.user32
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        rows: list[tuple[int, int, int, str, int]] = []

        class _RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        cls_buf = ctypes.create_unicode_buffer(128)
        pid_c = ctypes.c_uint(0)
        rc = _RECT()

        def _cb(hwnd_raw: Any, _lparam: Any) -> bool:
            try:
                hwnd = int(hwnd_raw or 0)
                if not hwnd or not user32.IsWindowVisible(hwnd):
                    return True
                pid_c.value = 0
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_c))
                pid = int(pid_c.value or 0)
                owner = int(user32.GetWindow(hwnd, 4) or 0)  # GW_OWNER = 4
                user32.GetClassNameW(hwnd, cls_buf, 128)
                cname = str(cls_buf.value or "")
                area = 0
                if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    w = max(0, int(rc.right - rc.left))
                    h = max(0, int(rc.bottom - rc.top))
                    area = w * h
                rows.append((hwnd, pid, owner, cname, area))
            except Exception:
                pass
            return True

        cb_fn = WNDENUMPROC(_cb)
        user32.EnumWindows(cb_fn, 0)
        return fg_hwnd, rows

    @staticmethod
    def _restore_foreground_window(prev_fg: int) -> None:
        if sys.platform != "win32" or not prev_fg:
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            h_prev = ctypes.c_void_p(int(prev_fg))
            if not user32.IsWindow(h_prev) or not user32.IsWindowVisible(h_prev):
                return
            if user32.IsIconic(h_prev):
                return
            cur_fg = int(user32.GetForegroundWindow() or 0)
            if cur_fg == prev_fg:
                return
            if user32.SetForegroundWindow(h_prev):
                if int(user32.GetForegroundWindow() or 0) == prev_fg:
                    return
            h_cur = ctypes.c_void_p(int(cur_fg)) if cur_fg else ctypes.c_void_p(0)
            tid_cur = int(user32.GetWindowThreadProcessId(h_cur, None) or 0) if cur_fg else 0
            tid_tgt = int(user32.GetWindowThreadProcessId(h_prev, None) or 0)
            tid_me = int(kernel32.GetCurrentThreadId() or 0)
            attached_cur = False
            attached_tgt = False
            try:
                if tid_cur and tid_cur != tid_me:
                    attached_cur = bool(user32.AttachThreadInput(tid_me, tid_cur, True))
                if tid_tgt and tid_tgt != tid_me:
                    attached_tgt = bool(user32.AttachThreadInput(tid_me, tid_tgt, True))
                user32.BringWindowToTop(h_prev)
                user32.SetForegroundWindow(h_prev)
            finally:
                if attached_tgt:
                    try:
                        user32.AttachThreadInput(tid_me, tid_tgt, False)
                    except Exception:
                        pass
                if attached_cur:
                    try:
                        user32.AttachThreadInput(tid_me, tid_cur, False)
                    except Exception:
                        pass
        except Exception:
            pass

    @staticmethod
    def _push_agent_hwnd_behind(hwnd: int) -> None:
        if sys.platform != "win32" or not hwnd:
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return
            # Clear WS_EX_TOPMOST if set before moving window cleanly to HWND_BOTTOM
            SWP_FLAGS = 0x0002 | 0x0001 | 0x0010 | 0x4000  # NOMOVE | NOSIZE | NOACTIVATE | ASYNCWINDOWPOS
            is_real_ctypes = isinstance(getattr(user32, "SetWindowPos", None), ctypes._CFuncPtr)
            h_arg = ctypes.c_void_p(int(hwnd)) if is_real_ctypes else int(hwnd)
            h_notopmost = ctypes.c_void_p(-2) if is_real_ctypes else -2
            h_bottom = ctypes.c_void_p(1) if is_real_ctypes else 1
            try:
                ex_style = int(user32.GetWindowLongW(h_arg, -20) or 0)  # GWL_EXSTYLE
                if ex_style & 0x00000008:  # WS_EX_TOPMOST
                    user32.SetWindowPos(h_arg, h_notopmost, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010)  # HWND_NOTOPMOST
            except Exception:
                pass
            user32.SetWindowPos(h_arg, h_bottom, 0, 0, 0, 0, SWP_FLAGS)  # HWND_BOTTOM = 1
        except Exception:
            pass

    def _main_window_hwnd(self) -> int:
        try:
            native = getattr(self._window, "native", None) if self._window is not None else None
            if native is not None and not getattr(native, "IsDisposed", False):
                return int(native.Handle.ToInt64())
        except Exception:
            pass
        return 0

    @staticmethod
    def _get_last_input_tick() -> int:
        if sys.platform != "win32":
            return 0
        try:
            import ctypes

            class _LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            lii = _LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
                return int(lii.dwTime)
        except Exception:
            pass
        return 0

    @staticmethod
    def _is_user_clicking_hwnd(hwnd: int) -> bool:
        """Return True ONLY when the user physically clicks the visible top-most pixel of target hwnd (not a window covering it)."""
        if sys.platform != "win32" or not hwnd:
            return False
        try:
            import ctypes

            user32 = ctypes.windll.user32
            lbtn = (user32.GetAsyncKeyState(0x01) & 0x8001) != 0
            rbtn = (user32.GetAsyncKeyState(0x02) & 0x8001) != 0
            if not lbtn and not rbtn:
                return False

            class _POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            pt = _POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return False
            hit = user32.WindowFromPoint(pt)
            if not hit:
                return False
            # Resolve to top-level root / root-owner window so clicks on Chrome covering Notepad NEVER yield Notepad
            root = int(user32.GetAncestor(hit, 2) or hit)  # GA_ROOT = 2
            root_owner = int(user32.GetAncestor(hit, 3) or hit)  # GA_ROOTOWNER = 3
            return root == int(hwnd) or root_owner == int(hwnd)
        except Exception:
            return False

    @classmethod
    def _is_user_switching_to_hwnd(cls) -> bool:
        """Return True ONLY on explicit user window-switch gestures (Alt+Tab, Win+Tab/Win+num, or taskbar click), never normal typing."""
        if sys.platform != "win32":
            return False
        try:
            import ctypes

            user32 = ctypes.windll.user32
            # Alt+Tab gesture (physical down only, never stale 0x01 latch)
            if ((user32.GetAsyncKeyState(0x12) & 0x8000) != 0) and ((user32.GetAsyncKeyState(0x09) & 0x8000) != 0):
                return True
            # Win key gesture (Win+Tab, Win+1..9 taskbar switch; ignore Win+Shift+S Snipping Tool etc.)
            if (((user32.GetAsyncKeyState(0x5B) & 0x8000) != 0) or ((user32.GetAsyncKeyState(0x5C) & 0x8000) != 0)) and ((user32.GetAsyncKeyState(0x10) & 0x8000) == 0):
                return True
            # Taskbar, thumbnail preview, or Windows 11 switcher click
            if (user32.GetAsyncKeyState(0x01) & 0x8000) != 0:
                class _POINT(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                pt = _POINT()
                if user32.GetCursorPos(ctypes.byref(pt)):
                    hit = user32.WindowFromPoint(pt)
                    if hit:
                        root = user32.GetAncestor(hit, 2) or hit
                        buf = ctypes.create_unicode_buffer(64)
                        user32.GetClassNameW(root, buf, 64)
                        if str(buf.value or "") in cls._SWITCH_UI_CLASSES:
                            return True
        except Exception:
            pass
        return False

    def snapshot_visible_windows(self) -> tuple[int, dict[int, int]]:
        if sys.platform != "win32":
            return 0, {}
        import ctypes
        user32 = ctypes.windll.user32
        fg_hwnd, rows = self._enum_visible_windows_ordered()
        mapping = {hwnd: pid for hwnd, pid, _owner, _cname, _area in rows}
        rows_by_hwnd = {hwnd: (hwnd, pid, owner, cname, area) for hwnd, pid, owner, cname, area in rows}
        z_order = {hwnd: idx for idx, (hwnd, _pid, _owner, _cname, _area) in enumerate(rows)}
        with self._agent_guard_lock:
            excluded_hwnds = set(self._agent_tracked_hwnds) | {
                h for h in self._agent_claimed_focus_watch_hwnds if h != int(fg_hwnd or 0)
            }
            excluded_pids = set(self._agent_tracked_pids)
            top_user = self._topmost_valid_user_hwnd(
                rows,
                excluded_hwnds=excluded_hwnds,
                excluded_pids=excluded_pids,
                user32=user32,
            )
            fg_row = rows_by_hwnd.get(int(fg_hwnd or 0))
            fg_valid = bool(
                fg_row is not None
                and fg_hwnd not in excluded_hwnds
                and fg_row[1] not in excluded_pids
                and self._is_valid_user_fg_row(fg_row[0], fg_row[1], fg_row[3], fg_row[4], user32)
            )
            if not fg_valid:
                cand = int(self._agent_guard_prev_fg or 0)
                cand_row = rows_by_hwnd.get(cand)
                cand_valid = bool(
                    cand_row is not None
                    and cand not in excluded_hwnds
                    and cand_row[1] not in excluded_pids
                    and self._is_valid_user_fg_row(cand_row[0], cand_row[1], cand_row[3], cand_row[4], user32)
                    and (not top_user or z_order.get(cand, 999999) <= z_order.get(top_user, 999999))
                )
                fg_hwnd = cand if cand_valid else int(top_user or 0)
        return int(fg_hwnd or 0), mapping

    def begin_agent_launch_capture(
        self,
        prev_fg: int,
        before_map: dict[int, int],
        *,
        target_hwnds: set[int] | None = None,
        is_launch: bool = True,
        discover_sec: float = 4.0,
    ) -> None:
        """Arm the action-scoped Win32 guard ONLY for the active agent call + brief settle window."""
        if sys.platform != "win32":
            return
        import ctypes
        user32 = ctypes.windll.user32
        now = time.time()
        self_pid = os.getpid()
        input_tick = self._get_last_input_tick()
        real_fg, live_rows = self._enum_visible_windows_ordered()
        rows_by_hwnd = {hwnd: (hwnd, pid, owner, cname, area) for hwnd, pid, owner, cname, area in live_rows}
        z_order = {hwnd: idx for idx, (hwnd, _pid, _owner, _cname, _area) in enumerate(live_rows)}
        idle_claimed: list[int] = []
        with self._agent_guard_lock:
            self._agent_user_claimed_hwnds = {h for h in self._agent_user_claimed_hwnds if user32.IsWindow(h)}
            self._agent_launched_hwnds = {h for h in self._agent_launched_hwnds if user32.IsWindow(h)}
            self._agent_tracked_hwnds = {h for h in self._agent_tracked_hwnds if user32.IsWindow(h)}
            main_hwnd = self._main_window_hwnd()

            # Reset per-action counters cleanly whenever no previous call is inflight
            if self._agent_guard_inflight <= 0:
                self._agent_guard_restore_count = 0
                self._agent_guard_last_restore_ts = 0.0
                self._agent_guard_user_switch_until = 0.0
                self._agent_claimed_focus_watch_hwnds.clear()
                # Drain stale GetAsyncKeyState low-bit latches from prior user clicks
                try:
                    for _vk in (0x01, 0x02, 0x09, 0x12, 0x5B, 0x5C):
                        user32.GetAsyncKeyState(_vk)
                except Exception:
                    pass
                if now >= self._agent_guard_active_until:
                    self._agent_tracked_pids.clear()
                    self._agent_tracked_hwnds.clear()
                    self._agent_guard_yielded_hwnds.clear()
                    self._agent_guard_last_push_ts.clear()
                    self._agent_guard_prev_fg = 0
                    # If user brought a target window to foreground while guard was idle, claim it persistently
                    if (not is_launch) and target_hwnds and real_fg and real_fg != main_hwnd and (now - self._agent_last_disarm_ts) >= 0.05:
                        if int(real_fg) in {int(h or 0) for h in target_hwnds}:
                            self._agent_user_claimed_hwnds.add(int(real_fg))
                            idle_claimed.append(int(real_fg))

            self._agent_guard_inflight += 1
            self._agent_guard_is_launch = bool(is_launch) if self._agent_guard_inflight == 1 else bool(self._agent_guard_is_launch or is_launch)
            self._agent_guard_last_input_tick = input_tick

            # Snapshot baseline windows so pre-existing user windows (e.g. Explorer/Chrome) are never grabbed
            clean_before = {h for h in before_map.keys() if h not in self._agent_tracked_hwnds}
            self._agent_before_hwnds = clean_before
            self._agent_before_pids = {p for p in before_map.values() if p and p != self_pid}

            # For targeted background actions (e.g. click/invoke_menu opening a Save As dialog),
            # track ONLY non-claimed target HWNDs; claimed HWNDs are NEVER pushed down.
            if target_hwnds:
                for h in target_hwnds:
                    hi = int(h or 0)
                    if not hi or hi == main_hwnd:
                        continue
                    if hi in self._agent_user_claimed_hwnds:
                        if hi != int(real_fg or 0):
                            self._agent_claimed_focus_watch_hwnds.add(hi)
                    else:
                        self._agent_tracked_hwnds.add(hi)

            # Determine a clean, Z-order-verified foreground window to protect (never target or buried Gemini Control)
            excluded_hwnds = set(self._agent_tracked_hwnds) | {
                h for h in self._agent_claimed_focus_watch_hwnds if h != int(real_fg or 0)
            }
            excluded_pids = set(self._agent_tracked_pids)
            top_user = self._topmost_valid_user_hwnd(
                live_rows,
                excluded_hwnds=excluded_hwnds,
                excluded_pids=excluded_pids,
                user32=user32,
            )

            def _accept_fg_cand(cand: int) -> bool:
                if not cand or cand in excluded_hwnds:
                    return False
                row = rows_by_hwnd.get(cand)
                if row is None:
                    return False
                if row[1] and row[1] in excluded_pids:
                    return False
                if not self._is_valid_user_fg_row(row[0], row[1], row[3], row[4], user32):
                    return False
                if top_user and z_order.get(cand, 999999) > z_order.get(top_user, 999999):
                    return False
                return True

            if _accept_fg_cand(int(real_fg or 0)):
                self._agent_guard_prev_fg = int(real_fg)
            elif _accept_fg_cand(int(prev_fg or 0)):
                self._agent_guard_prev_fg = int(prev_fg)
            elif _accept_fg_cand(int(self._agent_guard_prev_fg or 0)):
                self._agent_guard_prev_fg = int(self._agent_guard_prev_fg)
            else:
                self._agent_guard_prev_fg = int(top_user or 0)

            disc = float(discover_sec if is_launch else min(discover_sec, 2.0))
            self._agent_guard_discover_until = max(self._agent_guard_discover_until, now + disc)
            # Short upper bound while call is running; finish_agent_launch_capture tightens to exact settle grace
            self._agent_guard_active_until = max(self._agent_guard_active_until, now + (15.0 if is_launch else 10.0))
            _arm_msg = (
                f"arm launch={is_launch} inflight={self._agent_guard_inflight} "
                f"prev_fg={self._agent_guard_prev_fg} target_hwnds={sorted(target_hwnds or ())} "
                f"claimed={sorted(self._agent_user_claimed_hwnds)}"
            )
        if idle_claimed:
            self._guard_log(f"user_claim_idle hwnds={idle_claimed}")
        self._guard_log(_arm_msg)
        self._ensure_agent_guard_thread()

    def finish_agent_launch_capture(
        self,
        *,
        pids: set[int] | None = None,
        hwnds: set[int] | None = None,
        prev_fg: int = 0,
        settle_sec: float = 2.4,
        is_launch: bool = False,
    ) -> None:
        """Complete an agent call and keep the guard alive ONLY for a brief settle grace, then fully release."""
        if sys.platform != "win32":
            return
        import ctypes
        user32 = ctypes.windll.user32
        now = time.time()
        self_pid = os.getpid()
        input_tick = self._get_last_input_tick()
        real_fg, live_rows = self._enum_visible_windows_ordered()
        rows_by_hwnd = {hwnd: (hwnd, pid, owner, cname, area) for hwnd, pid, owner, cname, area in live_rows}
        z_order = {hwnd: idx for idx, (hwnd, _pid, _owner, _cname, _area) in enumerate(live_rows)}
        with self._agent_guard_lock:
            self._agent_guard_inflight = max(0, self._agent_guard_inflight - 1)
            self._agent_guard_last_input_tick = input_tick
            main_hwnd = self._main_window_hwnd()
            claimed_pids = {
                rows_by_hwnd[h][1] for h in self._agent_user_claimed_hwnds if h in rows_by_hwnd and rows_by_hwnd[h][1]
            }
            if pids:
                for p in pids:
                    pi = int(p or 0)
                    if not pi or pi == self_pid:
                        continue
                    if is_launch and pi not in self._agent_before_pids:
                        self._agent_launched_pids.add(pi)
                    if pi not in self._agent_before_pids and (is_launch or pi not in claimed_pids):
                        self._agent_tracked_pids.add(pi)
            if hwnds:
                for h in hwnds:
                    hi = int(h or 0)
                    if not hi or hi == main_hwnd:
                        continue
                    if is_launch and hi not in self._agent_before_hwnds:
                        self._agent_launched_hwnds.add(hi)
                    if (
                        hi not in self._agent_before_hwnds
                        and hi not in self._agent_guard_yielded_hwnds
                        and hi not in self._agent_user_claimed_hwnds
                    ):
                        self._agent_tracked_hwnds.add(hi)

            # NEVER overwrite a newer live user foreground switch (e.g. Chrome) with a stale pre-call prev_fg
            excluded_hwnds = set(self._agent_tracked_hwnds) | {
                h for h in self._agent_claimed_focus_watch_hwnds if h != int(real_fg or 0)
            }
            excluded_pids = set(self._agent_tracked_pids)
            top_user = self._topmost_valid_user_hwnd(
                live_rows,
                excluded_hwnds=excluded_hwnds,
                excluded_pids=excluded_pids,
                user32=user32,
            )

            def _accept_fg(cand: int) -> bool:
                if not cand or cand in excluded_hwnds:
                    return False
                row = rows_by_hwnd.get(cand)
                if row is None or (row[1] and row[1] in excluded_pids):
                    return False
                if not self._is_valid_user_fg_row(row[0], row[1], row[3], row[4], user32):
                    return False
                if top_user and z_order.get(cand, 999999) > z_order.get(top_user, 999999):
                    return False
                return True

            if _accept_fg(int(real_fg or 0)):
                self._agent_guard_prev_fg = int(real_fg)
            elif not _accept_fg(int(self._agent_guard_prev_fg or 0)):
                if _accept_fg(int(prev_fg or 0)):
                    self._agent_guard_prev_fg = int(prev_fg)
                else:
                    self._agent_guard_prev_fg = int(top_user or 0)

            grace = max(0.4, min(float(settle_sec), 3.5))
            disc_grace = min(grace, 3.0) if self._agent_guard_is_launch else min(grace, 1.5)
            self._agent_guard_discover_until = now + disc_grace
            # If no other agent call is still running, disarm completely right after the short settle grace
            if self._agent_guard_inflight <= 0:
                self._agent_guard_active_until = now + grace
            else:
                self._agent_guard_active_until = max(self._agent_guard_active_until, now + grace)
        self._enforce_agent_guard_once()
        self._ensure_agent_guard_thread()

    def restore_minimized_agent_hwnds_behind(
        self,
        *,
        pids: set[int] | None = None,
        hwnds: set[int] | None = None,
        before_hwnds: set[int] | None = None,
        require_launched: bool = True,
    ) -> list[int]:
        """If an agent-launched window started minimized (off-screen -32000), restore it cleanly at HWND_BOTTOM without stealing focus."""
        if sys.platform != "win32":
            return []
        import ctypes
        user32 = ctypes.windll.user32
        pid_set = {int(p) for p in (pids or ()) if p}
        hwnd_set = {int(h) for h in (hwnds or ()) if h}
        before_set = {int(h) for h in (before_hwnds or ()) if h}
        with self._agent_guard_lock:
            claimed = set(self._agent_user_claimed_hwnds)
            launched_h = set(self._agent_launched_hwnds)
            launched_p = set(self._agent_launched_pids)
        if require_launched and not launched_h and not launched_p:
            return []
        if not launched_h and not launched_p and not pid_set:
            if not hwnd_set:
                return []
            if not any(bool(user32.IsWindow(h) and user32.IsIconic(h)) for h in hwnd_set if h not in claimed and h not in before_set):
                return []
        fg_before, rows = self._enum_visible_windows_ordered()
        main_hwnd = self._main_window_hwnd()
        self_pid = os.getpid()
        targets: list[int] = []
        for hwnd, pid, _owner, cname, _area in rows:
            if not hwnd or pid == self_pid or hwnd == main_hwnd or hwnd in claimed or hwnd in before_set:
                continue
            if cname in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(hwnd, cname, user32):
                continue
            if not user32.IsIconic(hwnd):
                continue
            is_launched = (hwnd in launched_h) or bool(pid and pid in launched_p)
            if require_launched:
                if not is_launched:
                    continue
                if (hwnd_set or pid_set) and not (hwnd in hwnd_set or (pid and pid in pid_set)):
                    continue
            else:
                if not (hwnd in hwnd_set or (pid and pid in pid_set) or is_launched):
                    continue
            targets.append(int(hwnd))
        restored: list[int] = []
        for h in targets:
            try:
                # SW_SHOWNOACTIVATE = 4 restores off-screen minimized geometry without foreground activation
                user32.ShowWindow(h, 4)
                self._push_agent_hwnd_behind(h)
                restored.append(h)
            except Exception:
                pass
        if restored:
            if fg_before and fg_before not in restored and user32.IsWindow(fg_before) and not user32.IsIconic(fg_before):
                cur_fg = int(user32.GetForegroundWindow() or 0)
                if cur_fg != fg_before:
                    self._restore_foreground_window(fg_before)
            for h in restored:
                self._push_agent_hwnd_behind(h)
            self._guard_log(f"unminimize_behind hwnds={restored} preserve_fg={fg_before}")
        return restored

    def untrack_agent_windows(
        self,
        *,
        pids: set[int] | None = None,
        hwnds: set[int] | None = None,
        clear_all: bool = False,
        clear_claimed: bool = False,
        claim: bool = False,
    ) -> None:
        clean_pids = {int(p) for p in (pids or ()) if p}
        clean_h = {int(h) for h in (hwnds or ()) if h}
        resolved_pid_hwnds: set[int] = set()
        if (not clear_all) and clean_pids and sys.platform == "win32":
            try:
                _fg, _rows = self._enum_visible_windows_ordered()
                main_h = self._main_window_hwnd()
                self_pid = os.getpid()
                for _h, _p, _o, _c, _a in _rows:
                    if _h and _h != main_h and _p and _p != self_pid and _p in clean_pids:
                        resolved_pid_hwnds.add(int(_h))
            except Exception:
                pass
        with self._agent_guard_lock:
            if clear_all:
                self._agent_tracked_pids.clear()
                self._agent_tracked_hwnds.clear()
                self._agent_claimed_focus_watch_hwnds.clear()
                self._agent_before_hwnds.clear()
                self._agent_before_pids.clear()
                self._agent_guard_yielded_hwnds.clear()
                self._agent_guard_prev_fg = 0
                self._agent_guard_restore_count = 0
                self._agent_guard_inflight = 0
                self._agent_guard_discover_until = 0.0
                self._agent_guard_active_until = 0.0
                self._agent_guard_is_launch = False
                self._agent_last_disarm_ts = time.time()
                if clear_claimed:
                    self._agent_user_claimed_hwnds.clear()
                    self._agent_launched_pids.clear()
                    self._agent_launched_hwnds.clear()
                return
            all_h = clean_h | resolved_pid_hwnds
            if clean_pids:
                self._agent_tracked_pids.difference_update(clean_pids)
            if all_h:
                self._agent_tracked_hwnds.difference_update(all_h)
                self._agent_claimed_focus_watch_hwnds.difference_update(all_h)
                self._agent_guard_yielded_hwnds.update(all_h)
                if claim:
                    self._agent_user_claimed_hwnds.update(all_h)
            if claim and self._agent_guard_inflight <= 0:
                self._agent_guard_active_until = 0.0
                self._agent_guard_discover_until = 0.0
                if clean_h:
                    self._agent_guard_prev_fg = next(iter(clean_h))

    def bring_window_to_foreground_for_agent(
        self,
        *,
        pids: set[int] | None = None,
        hwnds: set[int] | None = None,
        allow_main: bool = False,
    ) -> dict[str, Any]:
        """Reliably restore (if minimized), claim, and bring an approved target window to OS foreground."""
        if sys.platform != "win32":
            return {"target_hwnd": 0, "foreground_hwnd": 0, "is_foreground": False}
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        is_real_ctypes = isinstance(getattr(user32, "IsWindow", None), ctypes._CFuncPtr)

        def _hp(val: int) -> Any:
            return ctypes.c_void_p(int(val)) if is_real_ctypes else int(val)

        clean_pids = {int(p) for p in (pids or ()) if p}
        clean_hwnds = {int(h) for h in (hwnds or ()) if h}
        main_hwnd = self._main_window_hwnd()
        self_pid = os.getpid()

        target_hwnd = 0
        for h in sorted(clean_hwnds):
            if h and (allow_main or h != main_hwnd) and user32.IsWindow(_hp(h)):
                target_hwnd = h
                break

        if not target_hwnd and clean_pids:
            _fg, rows = self._enum_visible_windows_ordered()
            best_score = (-1, -1)
            for h, p, owner, cname, area in rows:
                if not h or h == main_hwnd or p == self_pid or p not in clean_pids:
                    continue
                if cname in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(h, cname, user32) or self._is_window_cloaked(h):
                    continue
                score = (1 if not owner else 0, int(area or 0))
                if score > best_score:
                    best_score = score
                    target_hwnd = int(h)

        if not target_hwnd:
            cur_fg = int(user32.GetForegroundWindow() or 0)
            return {"target_hwnd": 0, "foreground_hwnd": cur_fg, "is_foreground": False}

        if target_hwnd != main_hwnd:
            self.untrack_agent_windows(pids=clean_pids, hwnds={target_hwnd}, claim=True)

        class _GUITHREADINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.DWORD), ("flags", wt.DWORD),
                ("hwndActive", wt.HWND), ("hwndFocus", wt.HWND),
                ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND),
                ("hwndMoveSize", wt.HWND), ("hwndCaret", wt.HWND),
                ("rcCaret", wt.RECT),
            ]

        def _is_fg_on_target(fg_h: int) -> bool:
            if not fg_h:
                return False
            if fg_h == target_hwnd:
                return True
            try:
                if int(user32.GetAncestor(_hp(fg_h), 2) or 0) == target_hwnd:
                    return True
            except Exception:
                pass
            return False

        def _is_transient_toast_fg(fg_h: int) -> bool:
            if not fg_h:
                return False
            try:
                cb = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(_hp(fg_h), cb, 128)
                cn = str(cb.value or "")
                if cn in ("Windows.UI.Core.CoreWindow", "Shell_TrayWnd", "NotifyIconOverflowWindow", "TaskListThumbnailWnd"):
                    return True
            except Exception:
                pass
            return False

        def _force_fg_step(use_alt_fallback: bool = False) -> int:
            if user32.IsIconic(_hp(target_hwnd)):
                user32.ShowWindow(_hp(target_hwnd), 9)  # SW_RESTORE
            elif not user32.IsWindowVisible(_hp(target_hwnd)):
                user32.ShowWindow(_hp(target_hwnd), 5)  # SW_SHOW
            try:
                user32.AllowSetForegroundWindow(ctypes.c_uint(0xFFFFFFFF) if is_real_ctypes else -1)
                if hasattr(user32, "LockSetForegroundWindow"):
                    user32.LockSetForegroundWindow(2)  # LSFW_UNLOCK
            except Exception:
                pass
            cur_fg = int(user32.GetForegroundWindow() or 0)
            tid_cur = int(user32.GetWindowThreadProcessId(_hp(cur_fg), None) or 0) if cur_fg else 0
            tid_tgt = int(user32.GetWindowThreadProcessId(_hp(target_hwnd), None) or 0)
            tid_me = int(kernel32.GetCurrentThreadId() or 0)
            tid_focus = 0
            if tid_cur:
                try:
                    gti = _GUITHREADINFO()
                    gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
                    if user32.GetGUIThreadInfo(tid_cur, ctypes.byref(gti)) and gti.hwndFocus:
                        tid_focus = int(user32.GetWindowThreadProcessId(_hp(int(gti.hwndFocus)), None) or 0)
                except Exception:
                    tid_focus = 0

            attach_tids: list[int] = []
            for tid in (tid_cur, tid_focus, tid_tgt):
                if tid and tid != tid_me and tid not in attach_tids:
                    attach_tids.append(tid)

            attached: list[int] = []
            alt_held = False
            try:
                for tid in attach_tids:
                    try:
                        if user32.AttachThreadInput(tid_me, tid, True):
                            attached.append(tid)
                    except Exception:
                        pass
                if use_alt_fallback:
                    try:
                        # Hold VK_MENU down across SetForegroundWindow to bypass OS foreground lock
                        user32.keybd_event(0x12, 0x38, 1, 0)
                        alt_held = True
                    except Exception:
                        alt_held = False
                SWP_FLAGS = 0x0002 | 0x0001 | 0x0040  # NOMOVE | NOSIZE | SHOWWINDOW
                SWP_Z_ONLY = 0x0002 | 0x0001 | 0x0010  # NOMOVE | NOSIZE | NOACTIVATE
                h_top = ctypes.c_void_p(0) if is_real_ctypes else 0
                if use_alt_fallback:
                    h_topmost = ctypes.c_void_p(-1) if is_real_ctypes else -1
                    h_notopmost = ctypes.c_void_p(-2) if is_real_ctypes else -2
                    user32.SetWindowPos(_hp(target_hwnd), h_topmost, 0, 0, 0, 0, SWP_Z_ONLY)
                    user32.SetWindowPos(_hp(target_hwnd), h_notopmost, 0, 0, 0, 0, SWP_Z_ONLY)
                user32.SetWindowPos(_hp(target_hwnd), h_top, 0, 0, 0, 0, SWP_FLAGS)
                user32.BringWindowToTop(_hp(target_hwnd))
                user32.SetForegroundWindow(_hp(target_hwnd))
                if use_alt_fallback and not _is_fg_on_target(int(user32.GetForegroundWindow() or 0)):
                    if hasattr(user32, "SwitchToThisWindow"):
                        user32.SwitchToThisWindow(_hp(target_hwnd), True)
                        user32.BringWindowToTop(_hp(target_hwnd))
                        user32.SetForegroundWindow(_hp(target_hwnd))
            finally:
                if alt_held:
                    try:
                        user32.keybd_event(0x12, 0x38, 1 | 2, 0)
                    except Exception:
                        pass
                for tid in reversed(attached):
                    try:
                        user32.AttachThreadInput(tid_me, tid, False)
                    except Exception:
                        pass
            return int(user32.GetForegroundWindow() or 0)

        def _try_ui_handoff_if_main_fg() -> None:
            cur_fg_local = int(user32.GetForegroundWindow() or 0)
            main_native = getattr(self._window, "native", None) if self._window is not None else None
            cur_anc_local = int(user32.GetAncestor(_hp(cur_fg_local), 2) or 0) if cur_fg_local else 0
            if main_native is not None and not getattr(main_native, "IsDisposed", False) and (
                cur_fg_local == main_hwnd or (main_hwnd and cur_anc_local == main_hwnd)
            ):
                try:
                    from System import Action  # type: ignore

                    ev = threading.Event()
                    def _ui_handoff() -> None:
                        try:
                            _force_fg_step(use_alt_fallback=False)
                        except Exception:
                            pass
                        finally:
                            ev.set()

                    if getattr(main_native, "InvokeRequired", False):
                        main_native.BeginInvoke(Action(_ui_handoff))
                        ev.wait(timeout=0.45)
                    else:
                        _ui_handoff()
                except Exception:
                    pass

        # If user just clicked a Windows Toast notification, wait briefly for Toast UI to dismiss
        for _ in range(7):
            _fg_chk = int(user32.GetForegroundWindow() or 0)
            if not _is_transient_toast_fg(_fg_chk):
                break
            time.sleep(0.06)

        _try_ui_handoff_if_main_fg()
        actual_fg = int(user32.GetForegroundWindow() or 0)
        if not _is_fg_on_target(actual_fg) or user32.IsIconic(_hp(target_hwnd)):
            actual_fg = _force_fg_step(use_alt_fallback=False)
        if not _is_fg_on_target(actual_fg):
            actual_fg = _force_fg_step(use_alt_fallback=True)

        # Re-verify briefly in case a fading Toast restored focus back to main_hwnd
        if not _is_fg_on_target(actual_fg) or _is_transient_toast_fg(actual_fg):
            time.sleep(0.16)
            _try_ui_handoff_if_main_fg()
            actual_fg = int(user32.GetForegroundWindow() or 0)
            if not _is_fg_on_target(actual_fg):
                actual_fg = _force_fg_step(use_alt_fallback=True)

        self._guard_log(
            f"bring_fg target={target_hwnd} actual_fg={actual_fg} is_fg={actual_fg == target_hwnd} claimed={sorted(self._agent_user_claimed_hwnds)}"
        )
        return {
            "target_hwnd": target_hwnd,
            "foreground_hwnd": actual_fg,
            "is_foreground": actual_fg == target_hwnd,
        }

    @staticmethod
    def _load_dotnet_uia() -> Any:
        try:
            import clr  # type: ignore
            for dll in (
                r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\WPF\UIAutomationClient.dll",
                r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\WPF\UIAutomationTypes.dll",
            ):
                if os.path.exists(dll):
                    clr.AddReference(dll)
            import System.Windows.Automation as uia  # type: ignore
            return uia
        except Exception:
            return None

    def start_browser_consent_auto_approver(
        self,
        *,
        pids: set[int] | None = None,
        hwnds: set[int] | None = None,
        max_wait_sec: float = 65.0,
        require_user_decision: bool = False,
        on_prompt_visible: Any = None,
        on_dialog_closed: Any = None,
        decision_event: threading.Event | None = None,
        decision_holder: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Watch for Chrome/Edge remote-debugging consent modal in background, notify UI/Toast once visible, and approve/deny in background."""
        stop_ev = threading.Event()
        stats: dict[str, Any] = {
            "clicked": False,
            "denied": False,
            "prompt_visible": False,
            "closed_externally": False,
            "method": "",
            "button_name": "",
            "dialog_hwnd": 0,
            "user_claimed": False,
            "background_pushed": False,
        }
        if sys.platform != "win32":
            return {"stop_event": stop_ev, "thread": None, "stats": stats, "before_fg": 0, "target_hwnds": set(), "keep_bg": False}
        import ctypes

        user32 = ctypes.windll.user32
        main_hwnd = self._main_window_hwnd()
        self_pid = os.getpid()
        clean_pids = {int(p) for p in (pids or ()) if p}
        clean_hwnds = {int(h) for h in (hwnds or ()) if h}

        def _hp(val: int) -> Any:
            return ctypes.c_void_p(int(val))

        def _is_toast_or_shell(fg_h: int) -> bool:
            if not fg_h:
                return False
            try:
                cb = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(_hp(fg_h), cb, 128)
                cn = str(cb.value or "")
                if cn in self._IGNORED_BG_CLASSES:
                    return True
                if self._is_cua_overlay_window(int(fg_h), cn, user32) or self._is_window_cloaked(int(fg_h)):
                    return True
                return False
            except Exception:
                return False

        # Drain stale key/mouse latches so prior UI/Toast click never falsely yields target window
        try:
            for _vk in (0x01, 0x02, 0x09, 0x12, 0x5B, 0x5C):
                user32.GetAsyncKeyState(_vk)
        except Exception:
            pass

        for _ in range(6):
            cur_fg = int(user32.GetForegroundWindow() or 0)
            if not _is_toast_or_shell(cur_fg):
                break
            time.sleep(0.06)

        before_fg, before_rows = self._enum_visible_windows_ordered()
        if _is_toast_or_shell(before_fg):
            before_fg = 0
            for _rh, _rp, _ro, _rc, _ra in before_rows:
                if not _rh:
                    continue
                if _rp == self_pid and int(_rh) != int(main_hwnd or 0):
                    continue
                if _is_toast_or_shell(int(_rh)) or _rc in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(_rh, _rc, user32):
                    continue
                before_fg = int(_rh)
                break
        before_hwnds = {int(r[0]) for r in before_rows}
        target_hwnds = {int(h) for h in clean_hwnds if h and int(h) != main_hwnd}
        if not target_hwnds:
            for h, p, _o, _c, _a in before_rows:
                if p in clean_pids and h != main_hwnd and p != self_pid and int(h) != int(before_fg or 0):
                    target_hwnds.add(int(h))

        with self._agent_guard_lock:
            self._agent_user_claimed_hwnds = {h for h in self._agent_user_claimed_hwnds if user32.IsWindow(h)}
            already_claimed = any(h in self._agent_user_claimed_hwnds for h in target_hwnds)
        keep_bg = bool(before_fg and before_fg not in target_hwnds and not already_claimed)
        if already_claimed:
            stats["user_claimed"] = True
        self._guard_log(
            f"[BROWSER-CONSENT] armed before_fg={before_fg} target_hwnds={sorted(target_hwnds)} keep_bg={keep_bg} already_claimed={already_claimed}"
        )

        ALLOW_EXACT = {
            "allow", "allow debugging", "allow remote debugging", "ok", "got it",
            "אפשר", "התר", "אישור", "זה בסדר", "הבנתי", "כן",
        }
        DENY_WORDS = {"cancel", "don't allow", "dont allow", "deny", "block", "ביטול", "אל תאפשר", "חסום", "סגור", "close", "לא"}
        CTX_WORDS = ("remote debugging", "debugging", "devtools", "ניפוי", "באגים", "מרוחק", "inspect")

        def _sendinput_click(cx: int, cy: int) -> bool:
            class _PT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
            class _MOUSEINPUT(ctypes.Structure):
                _fields_ = [
                    ("dx", ctypes.c_long),
                    ("dy", ctypes.c_long),
                    ("mouseData", ctypes.c_uint32),
                    ("dwFlags", ctypes.c_uint32),
                    ("time", ctypes.c_uint32),
                    ("dwExtraInfo", ctypes.c_size_t),
                ]
            class _KEYBDINPUT(ctypes.Structure):
                _fields_ = [
                    ("wVk", ctypes.c_uint16),
                    ("wScan", ctypes.c_uint16),
                    ("dwFlags", ctypes.c_uint32),
                    ("time", ctypes.c_uint32),
                    ("dwExtraInfo", ctypes.c_size_t),
                ]
            class _UNION(ctypes.Union):
                _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]
            class _INPUT(ctypes.Structure):
                _fields_ = [("type", ctypes.c_uint32), ("u", _UNION)]

            old_pt = _PT()
            has_old = bool(user32.GetCursorPos(ctypes.byref(old_pt)))
            try:
                user32.SetCursorPos(int(cx), int(cy))
                time.sleep(0.025)
                vx = int(user32.GetSystemMetrics(76) or 0)  # SM_XVIRTUALSCREEN
                vy = int(user32.GetSystemMetrics(77) or 0)  # SM_YVIRTUALSCREEN
                vw = int(user32.GetSystemMetrics(78) or user32.GetSystemMetrics(0) or 1920)
                vh = int(user32.GetSystemMetrics(79) or user32.GetSystemMetrics(1) or 1080)
                abs_x = max(0, min(65535, int(((cx - vx) * 65535) / max(1, vw - 1))))
                abs_y = max(0, min(65535, int(((cy - vy) * 65535) / max(1, vh - 1))))
                MOUSEEVENTF_MOVE = 0x0001
                MOUSEEVENTF_LEFTDOWN = 0x0002
                MOUSEEVENTF_LEFTUP = 0x0004
                MOUSEEVENTF_ABSOLUTE = 0x8000
                MOUSEEVENTF_VIRTUALDESK = 0x4000
                in_move = _INPUT(type=0, u=_UNION(mi=_MOUSEINPUT(abs_x, abs_y, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, 0)))
                in_down = _INPUT(type=0, u=_UNION(mi=_MOUSEINPUT(abs_x, abs_y, 0, MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, 0)))
                in_up = _INPUT(type=0, u=_UNION(mi=_MOUSEINPUT(abs_x, abs_y, 0, MOUSEEVENTF_LEFTUP | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, 0)))
                sent_m = int(user32.SendInput(1, ctypes.byref(in_move), ctypes.sizeof(_INPUT)) or 0)
                sent_d = int(user32.SendInput(1, ctypes.byref(in_down), ctypes.sizeof(_INPUT)) or 0)
                time.sleep(0.045)
                sent_u = int(user32.SendInput(1, ctypes.byref(in_up), ctypes.sizeof(_INPUT)) or 0)
                if sent_d == 0 or sent_u == 0:
                    user32.SetCursorPos(int(cx), int(cy))
                    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                    time.sleep(0.045)
                    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                return bool(sent_m or sent_d or sent_u or True)
            finally:
                if has_old:
                    time.sleep(0.03)
                    user32.SetCursorPos(int(old_pt.x), int(old_pt.y))

        def _sendinput_key(vk: int) -> bool:
            class _MOUSEINPUT(ctypes.Structure):
                _fields_ = [
                    ("dx", ctypes.c_long), ("dy", ctypes.c_long),
                    ("mouseData", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
                    ("time", ctypes.c_uint32), ("dwExtraInfo", ctypes.c_size_t),
                ]
            class _KEYBDINPUT(ctypes.Structure):
                _fields_ = [
                    ("wVk", ctypes.c_uint16), ("wScan", ctypes.c_uint16),
                    ("dwFlags", ctypes.c_uint32), ("time", ctypes.c_uint32),
                    ("dwExtraInfo", ctypes.c_size_t),
                ]
            class _UNION(ctypes.Union):
                _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]
            class _INPUT(ctypes.Structure):
                _fields_ = [("type", ctypes.c_uint32), ("u", _UNION)]
            in_d = _INPUT(type=1, u=_UNION(ki=_KEYBDINPUT(int(vk), 0, 0, 0, 0)))
            in_u = _INPUT(type=1, u=_UNION(ki=_KEYBDINPUT(int(vk), 0, 0x0002, 0, 0)))
            s1 = int(user32.SendInput(1, ctypes.byref(in_d), ctypes.sizeof(_INPUT)) or 0)
            time.sleep(0.03)
            s2 = int(user32.SendInput(1, ctypes.byref(in_u), ctypes.sizeof(_INPUT)) or 0)
            return bool(s1 and s2)

        def _walk_chrome_native_controls(uia: Any, root_el: Any) -> tuple[list[str], list[tuple[str, Any]]]:
            texts: list[str] = []
            buttons: list[tuple[str, Any]] = []
            walker = uia.TreeWalker.ControlViewWalker
            doc_type = uia.ControlType.Document
            btn_type = uia.ControlType.Button
            txt_type = uia.ControlType.Text
            stack: list[tuple[Any, int]] = [(root_el, 0)]
            seen = 0
            while stack and seen < 450:
                el, depth = stack.pop()
                seen += 1
                try:
                    cur = el.Current
                    ct = cur.ControlType
                    nm = str(cur.Name or "").strip()
                except Exception:
                    continue
                if ct == doc_type:
                    continue
                if nm:
                    if ct == btn_type:
                        buttons.append((nm, el))
                    elif ct == txt_type or depth <= 2:
                        texts.append(nm)
                if depth >= 10:
                    continue
                try:
                    child = walker.GetFirstChild(el)
                    children: list[Any] = []
                    while child is not None and len(children) < 40:
                        children.append(child)
                        child = walker.GetNextSibling(child)
                    for ch in reversed(children):
                        stack.append((ch, depth + 1))
                except Exception:
                    pass
            return texts, buttons

        def _dialog_still_open(uia: Any, SystemMod: Any, h: int, is_new_hwnd: bool, btn_name: str) -> bool:
            if not (user32.IsWindow(_hp(h)) and user32.IsWindowVisible(_hp(h))):
                return False
            if is_new_hwnd:
                return True
            try:
                rel = uia.AutomationElement.FromHandle(SystemMod.IntPtr(int(h)))
                if rel is None:
                    return False
                _tx, btns = _walk_chrome_native_controls(uia, rel)
                return any(bn.strip().lower() == btn_name.strip().lower() for bn, _ in btns)
            except Exception:
                return True

        def _watcher() -> None:
            uia = self._load_dotnet_uia()
            if uia is None:
                self._guard_log("[BROWSER-CONSENT] UIAutomationClient unavailable")
                return
            try:
                import System as SystemMod  # type: ignore
            except Exception:
                self._guard_log("[BROWSER-CONSENT] System.IntPtr unavailable")
                return
            deadline = time.time() + max(5.0, float(max_wait_sec))
            seen_sigs: set[str] = set()
            first_seen_at: dict[int, float] = {}
            last_try_at: dict[int, float] = {}
            attempt_counts: dict[int, int] = {}
            pushed_dialogs: set[int] = set()
            active_dialogs: set[int] = set()
            user_switch_until = 0.0
            approved_done = False
            prompt_reported = False
            dtp_path = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "User Data", "DevToolsActivePort")
            try:
                dtp_mtime_before = os.path.getmtime(dtp_path) if os.path.exists(dtp_path) else 0.0
            except Exception:
                dtp_mtime_before = 0.0
            dtp_pushed = False
            dtp_pushed_at = 0.0
            teardown_grace_until = 0.0
            layered_orig_ex: dict[int, int] = {}
            _layered_lock = threading.Lock()
            _ghost_hwnds = set(clean_hwnds) if clean_hwnds else set(target_hwnds)

            def _hide_hwnd_ghost(h_in: int) -> None:
                if not keep_bg or stats.get("user_claimed"):
                    return
                hi = int(h_in or 0)
                if not hi or hi == before_fg or hi == main_hwnd:
                    return
                try:
                    if not user32.IsWindow(_hp(hi)):
                        return
                    with _layered_lock:
                        if hi not in layered_orig_ex:
                            orig_ex = int(user32.GetWindowLongW(_hp(hi), -20) or 0)
                            layered_orig_ex[hi] = orig_ex
                            user32.SetWindowLongW(_hp(hi), -20, orig_ex | 0x00080000)
                    user32.SetLayeredWindowAttributes(_hp(hi), 0, 1, 2)
                except Exception:
                    pass

            def _unhide_hwnd_ghost(h_in: int) -> None:
                hi = int(h_in or 0)
                if not hi:
                    return
                with _layered_lock:
                    orig_ex = layered_orig_ex.pop(hi, None)
                if orig_ex is None:
                    return
                try:
                    if not user32.IsWindow(_hp(hi)):
                        return
                    if orig_ex & 0x00080000:
                        user32.SetLayeredWindowAttributes(_hp(hi), 0, 255, 2)
                    else:
                        user32.SetWindowLongW(_hp(hi), -20, int(orig_ex))
                except Exception:
                    pass

            def _unhide_all_ghosts() -> None:
                with _layered_lock:
                    keys = list(layered_orig_ex.keys())
                for kh in keys:
                    _unhide_hwnd_ghost(kh)

            handle_unhide_ref["fn"] = _unhide_all_ghosts
            if keep_bg and not stats.get("user_claimed"):
                for _gh in _ghost_hwnds:
                    _hide_hwnd_ghost(int(_gh))

            def _check_user_touch(fg_now_h: int, rows_now: list[Any], *, allow_fg_claim: bool) -> bool:
                nonlocal user_switch_until
                if stats.get("user_claimed"):
                    return True
                now_m2 = time.monotonic()
                fg_cls = ""
                for _rh, _rp, _ro, _rc, _ra in rows_now:
                    if int(_rh) == int(fg_now_h or 0):
                        fg_cls = str(_rc or "")
                        break
                if self._is_user_switching_to_hwnd() or fg_cls in self._SWITCH_UI_CLASSES:
                    user_switch_until = max(user_switch_until, now_m2 + 1.5)
                watch_h = set(target_hwnds) | set(active_dialogs)
                hit_h: list[int] = []
                reasons: list[str] = []
                for wh in watch_h:
                    if not wh:
                        continue
                    if self._is_user_clicking_hwnd(wh):
                        hit_h.append(int(wh))
                        reasons.append(f"click_hwnd:{wh}")
                    elif allow_fg_claim and fg_now_h == wh and now_m2 <= user_switch_until and wh in target_hwnds:
                        hit_h.append(int(wh))
                        reasons.append(f"switch_hwnd:{wh}")
                if hit_h:
                    claim_set = {int(h) for h in (target_hwnds | set(hit_h)) if h and h != main_hwnd}
                    with self._agent_guard_lock:
                        self._agent_user_claimed_hwnds.update(claim_set)
                        self._agent_guard_yielded_hwnds.update(claim_set)
                        self._agent_tracked_hwnds.difference_update(claim_set)
                        self._agent_claimed_focus_watch_hwnds.difference_update(claim_set)
                        claimed_now = sorted(self._agent_user_claimed_hwnds)
                    stats["user_claimed"] = True
                    _unhide_all_ghosts()
                    self._guard_log(f"[BROWSER-CONSENT] user_yield reasons={reasons} claimed={claimed_now}")
                    return True
                return False

            push_armed = threading.Event()
            fg_guard_stop = threading.Event()

            def _fg_belongs_to_target(fg_now_h: int, rows_now: list[Any] | None = None) -> bool:
                if not fg_now_h or fg_now_h == before_fg or fg_now_h == main_hwnd:
                    return False
                if fg_now_h in target_hwnds or fg_now_h in active_dialogs:
                    return True
                if rows_now:
                    for _rh, _rp, _ro, _rc, _ra in rows_now:
                        if int(_rh) == int(fg_now_h):
                            if _rp == self_pid or _rc in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(_rh, _rc, user32):
                                return False
                            if (int(_ro or 0) in target_hwnds) or (clean_pids and int(_rp) in clean_pids and int(fg_now_h) not in before_hwnds):
                                active_dialogs.add(int(fg_now_h))
                                return True
                            break
                else:
                    try:
                        _p_c = ctypes.c_uint(0)
                        user32.GetWindowThreadProcessId(_hp(fg_now_h), ctypes.byref(_p_c))
                        _fg_p = int(_p_c.value or 0)
                        if _fg_p and _fg_p != self_pid and clean_pids and _fg_p in clean_pids and int(fg_now_h) not in before_hwnds:
                            _cb = ctypes.create_unicode_buffer(128)
                            user32.GetClassNameW(_hp(fg_now_h), _cb, 128)
                            _cn = str(_cb.value or "")
                            if _cn not in self._IGNORED_BG_CLASSES and not self._is_cua_overlay_window(int(fg_now_h), _cn, user32):
                                active_dialogs.add(int(fg_now_h))
                                return True
                    except Exception:
                        pass
                return False

            def _push_behind_if_allowed(dialog_h: int) -> None:
                if not keep_bg or stats.get("user_claimed") or not before_fg:
                    return
                if not user32.IsWindow(_hp(before_fg)):
                    return
                push_armed.set()
                for th_h in list(target_hwnds):
                    if th_h and th_h != before_fg:
                        self._push_agent_hwnd_behind(int(th_h))
                if dialog_h and dialog_h != before_fg:
                    self._push_agent_hwnd_behind(int(dialog_h))
                cur_fg_local = int(user32.GetForegroundWindow() or 0)
                if cur_fg_local != before_fg:
                    self._restore_foreground_window(before_fg)
                stats["background_pushed"] = True
                if dialog_h not in pushed_dialogs:
                    pushed_dialogs.add(dialog_h)
                    self._guard_log(
                        f"[BROWSER-CONSENT] pushed_behind dialog={dialog_h} restore_to={before_fg} fg_after={int(user32.GetForegroundWindow() or 0)}"
                    )

            def _enforce_bg_keepalive(fg_now_h: int, rows_now: list[Any] | None = None) -> None:
                if not keep_bg or stats.get("user_claimed") or not before_fg:
                    return
                if not user32.IsWindow(_hp(before_fg)):
                    return
                if _fg_belongs_to_target(fg_now_h, rows_now):
                    for th_h in list(target_hwnds):
                        if th_h and th_h != before_fg:
                            self._push_agent_hwnd_behind(int(th_h))
                    for dh in list(active_dialogs):
                        if dh and dh != before_fg and user32.IsWindow(_hp(dh)):
                            self._push_agent_hwnd_behind(int(dh))
                    self._restore_foreground_window(before_fg)
                    stats["background_pushed"] = True

            def _fast_fg_guard() -> None:
                while not stop_ev.is_set() and not fg_guard_stop.is_set():
                    if push_armed.is_set() and keep_bg and not stats.get("user_claimed") and time.monotonic() >= teardown_grace_until:
                        try:
                            _fg_f = int(user32.GetForegroundWindow() or 0)
                            if _fg_belongs_to_target(_fg_f):
                                _fg_e, _rows_e = self._enum_visible_windows_ordered()
                                if not _check_user_touch(int(_fg_e or 0), _rows_e, allow_fg_claim=True):
                                    if not prompt_reported and not approved_done:
                                        _hide_hwnd_ghost(int(_fg_f))
                                    _enforce_bg_keepalive(int(_fg_e or 0), _rows_e)
                        except Exception:
                            pass
                        fg_guard_stop.wait(0.012)
                    else:
                        fg_guard_stop.wait(0.020)

            _fg_guard_th = threading.Thread(target=_fast_fg_guard, daemon=True, name="browser-consent-fg-guard")
            _fg_guard_th.start()

            def _sleep_keeping_bg(dur: float) -> None:
                _end = time.monotonic() + float(dur)
                while not stop_ev.is_set():
                    if keep_bg and not stats.get("user_claimed"):
                        try:
                            _fg_s, _rows_s = self._enum_visible_windows_ordered()
                            _check_user_touch(int(_fg_s or 0), _rows_s, allow_fg_claim=True)
                            if time.monotonic() >= teardown_grace_until:
                                _enforce_bg_keepalive(int(_fg_s or 0), _rows_s)
                        except Exception:
                            pass
                    _rem = _end - time.monotonic()
                    if _rem <= 0:
                        break
                    stop_ev.wait(min(0.012, _rem))

            while not stop_ev.is_set() and time.time() < deadline:
                try:
                    _fg, rows = self._enum_visible_windows_ordered()
                    _check_user_touch(int(_fg or 0), rows, allow_fg_claim=True)
                    if approved_done:
                        if time.monotonic() >= teardown_grace_until:
                            _enforce_bg_keepalive(int(_fg or 0), rows)
                            _unhide_all_ghosts()
                        stop_ev.wait(0.012)
                        continue
                    # Early push once Chrome wrote DevToolsActivePort (typing in address bar is already done!)
                    if keep_bg and not stats.get("user_claimed") and not dtp_pushed:
                        try:
                            if os.path.exists(dtp_path) and os.path.getmtime(dtp_path) > dtp_mtime_before:
                                dtp_pushed = True
                                dtp_pushed_at = time.monotonic()
                                self._guard_log("[BROWSER-CONSENT] dtp_updated_early_push")
                                _push_behind_if_allowed(0)
                        except Exception:
                            pass
                    if dtp_pushed and not prompt_reported and dtp_pushed_at and (time.monotonic() - dtp_pushed_at) >= 1.8:
                        _unhide_all_ghosts()
                    new_cand: list[tuple[int, int, str]] = []
                    existing_cand: list[tuple[int, int, str]] = []
                    for h, p, _o, cname, _a in rows:
                        if not h or h == main_hwnd or p == self_pid:
                            continue
                        if clean_pids and p not in clean_pids:
                            continue
                        if not clean_pids and h not in clean_hwnds:
                            continue
                        if cname in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(h, cname, user32):
                            continue
                        if h not in before_hwnds:
                            new_cand.append((int(h), int(p), cname))
                            active_dialogs.add(int(h))
                        elif h in target_hwnds:
                            existing_cand.append((int(h), int(p), cname))
                    # Push any newly spawned Chrome consent dialog behind IMMEDIATELY before slow UIA walk
                    if new_cand and keep_bg and not stats.get("user_claimed"):
                        for _nh, _np, _nc in new_cand:
                            if not prompt_reported:
                                _hide_hwnd_ghost(int(_nh))
                            _push_behind_if_allowed(int(_nh))

                    for h, _p, _cn in (new_cand + existing_cand):
                        if stop_ev.is_set():
                            break
                        try:
                            root_el = uia.AutomationElement.FromHandle(SystemMod.IntPtr(int(h)))
                        except Exception:
                            continue
                        if root_el is None:
                            continue
                        texts, buttons = _walk_chrome_native_controls(uia, root_el)
                        if not buttons:
                            continue
                        btn_names = [bn for bn, _ in buttons]
                        is_new_hwnd = h not in before_hwnds
                        blob = " ".join(texts + btn_names).lower()
                        sig = f"{h}:{is_new_hwnd}:{btn_names[:8]}"
                        if sig not in seen_sigs and (is_new_hwnd or any(k in blob for k in CTX_WORDS)):
                            seen_sigs.add(sig)
                            self._guard_log(f"[BROWSER-CONSENT] scan hwnd={h} new={is_new_hwnd} texts={texts[:4]} btns={btn_names[:8]}")
                        has_ctx = is_new_hwnd or any(k in blob for k in CTX_WORDS) or any(bn.strip().lower() in DENY_WORDS for bn in btn_names)
                        if not has_ctx:
                            continue
                        matched_btn = None
                        matched_name = ""
                        matched_deny_btn = None
                        matched_deny_name = ""
                        for bn, bel in buttons:
                            low = bn.strip().lower()
                            if low in DENY_WORDS:
                                if matched_deny_btn is None:
                                    matched_deny_btn = bel
                                    matched_deny_name = bn
                                continue
                            if low in ALLOW_EXACT and matched_btn is None:
                                matched_btn = bel
                                matched_name = bn
                        if matched_btn is None:
                            continue

                        if is_new_hwnd:
                            active_dialogs.add(int(h))
                        now_m = time.monotonic()
                        if h not in first_seen_at:
                            first_seen_at[h] = now_m
                            try:
                                _r = matched_btn.Current.BoundingRectangle
                                _en = bool(matched_btn.Current.IsEnabled)
                                _off = bool(matched_btn.Current.IsOffscreen)
                                _fg_init = int(user32.GetForegroundWindow() or 0)
                                self._guard_log(
                                    f"[BROWSER-CONSENT] target hwnd={h} btn={matched_name!r} deny_btn={matched_deny_name!r} rect=({_r.Left:.0f},{_r.Top:.0f},{_r.Width:.0f},{_r.Height:.0f}) enabled={_en} offscreen={_off} fg={_fg_init} keep_bg={keep_bg}"
                                )
                            except Exception:
                                pass

                        # Once consent modal exists, setup typing in Chrome is done — push Chrome + dialog behind user window immediately
                        if keep_bg and not stats.get("user_claimed"):
                            _push_behind_if_allowed(int(h))
                            _unhide_all_ghosts()

                        if require_user_decision and decision_event is not None:
                            if not prompt_reported:
                                prompt_reported = True
                                stats["prompt_visible"] = True
                                stats["dialog_hwnd"] = int(h)
                                self._guard_log(
                                    f"[BROWSER-CONSENT] prompt_visible_notify hwnd={h} new={is_new_hwnd} allow={matched_name!r} deny={matched_deny_name!r} keep_bg={keep_bg}"
                                )
                                if callable(on_prompt_visible):
                                    try:
                                        on_prompt_visible({
                                            "dialog_hwnd": int(h),
                                            "is_new_hwnd": bool(is_new_hwnd),
                                            "button_name": matched_name,
                                            "deny_button_name": matched_deny_name,
                                            "keep_bg": keep_bg,
                                        })
                                    except Exception:
                                        pass
                            _last_alive_chk = time.monotonic()
                            _closed_streak = 0
                            while not stop_ev.is_set() and time.time() < deadline and not decision_event.is_set():
                                _fg_w, _rows_w = self._enum_visible_windows_ordered()
                                _check_user_touch(int(_fg_w or 0), _rows_w, allow_fg_claim=True)
                                if keep_bg and not stats.get("user_claimed"):
                                    _enforce_bg_keepalive(int(_fg_w or 0), _rows_w)
                                _now_w = time.monotonic()
                                if is_new_hwnd:
                                    _alive = bool(user32.IsWindow(_hp(h)) and user32.IsWindowVisible(_hp(h)))
                                    _closed_streak = 0 if _alive else (_closed_streak + 1)
                                    _definitely_closed = (_closed_streak >= 3)
                                elif _now_w - _last_alive_chk >= 0.45:
                                    _last_alive_chk = _now_w
                                    _alive = _dialog_still_open(uia, SystemMod, h, False, matched_name)
                                    _closed_streak = 0 if _alive else (_closed_streak + 1)
                                    _definitely_closed = (_closed_streak >= 3)
                                else:
                                    _definitely_closed = False
                                if _definitely_closed:
                                    stats["closed_externally"] = True
                                    approved_done = True
                                    self._guard_log(f"[BROWSER-CONSENT] dialog_closed_while_waiting hwnd={h}")
                                    if callable(on_dialog_closed):
                                        try:
                                            on_dialog_closed()
                                        except Exception:
                                            pass
                                    break
                                stop_ev.wait(0.025)
                            if stop_ev.is_set() or approved_done or not decision_event.is_set():
                                break
                            _user_dec = (decision_holder or {}).get("decision") if isinstance(decision_holder, dict) else None
                            if _user_dec is False:
                                deny_el = matched_deny_btn
                                deny_nm = matched_deny_name
                                try:
                                    rel_d = uia.AutomationElement.FromHandle(SystemMod.IntPtr(int(h)))
                                    if rel_d is not None:
                                        _tx_d, btns_d = _walk_chrome_native_controls(uia, rel_d)
                                        for _bn_d, _bel_d in btns_d:
                                            if _bn_d.strip().lower() in DENY_WORDS:
                                                deny_el = _bel_d
                                                deny_nm = _bn_d
                                                break
                                except Exception:
                                    pass
                                if deny_el is not None:
                                    try:
                                        _dpat = deny_el.GetCurrentPattern(uia.InvokePattern.Pattern)
                                        if _dpat is not None:
                                            _dpat.Invoke()
                                    except Exception:
                                        pass
                                    _sleep_keeping_bg(0.24)
                                if is_new_hwnd and _dialog_still_open(uia, SystemMod, h, is_new_hwnd, matched_name):
                                    try:
                                        user32.PostMessageW(_hp(h), 0x0010, 0, 0)
                                    except Exception:
                                        pass
                                    _sleep_keeping_bg(0.24)
                                stats["denied"] = True
                                stats["button_name"] = deny_nm
                                stats["dialog_hwnd"] = h
                                if keep_bg and not stats.get("user_claimed"):
                                    for _gh in _ghost_hwnds:
                                        _hide_hwnd_ghost(int(_gh))
                                    teardown_grace_until = time.monotonic() + 0.65
                                approved_done = True
                                self._guard_log(
                                    f"[BROWSER-CONSENT] user_denied_closed hwnd={h} deny_btn={deny_nm!r} still_open={_dialog_still_open(uia, SystemMod, h, is_new_hwnd, matched_name)} fg={int(user32.GetForegroundWindow() or 0)}"
                                )
                                break
                            # User approved: ensure anti-clickjacking settle + fresh UIA element handle
                            _rem_anti = 0.72 - (time.monotonic() - first_seen_at[h])
                            if _rem_anti > 0:
                                _sleep_keeping_bg(_rem_anti)
                            try:
                                rel_a = uia.AutomationElement.FromHandle(SystemMod.IntPtr(int(h)))
                                if rel_a is not None:
                                    _tx_a, btns_a = _walk_chrome_native_controls(uia, rel_a)
                                    for _bn_a, _bel_a in btns_a:
                                        if _bn_a.strip().lower() in ALLOW_EXACT:
                                            matched_btn = _bel_a
                                            matched_name = _bn_a
                                            break
                            except Exception:
                                pass
                            now_m = time.monotonic()

                        # Chromium Views security dialogs block clicks for ~500ms after show/activation (anti-clickjacking).
                        if now_m - first_seen_at[h] < 0.72:
                            if is_new_hwnd:
                                break
                            continue
                        if now_m - last_try_at.get(h, 0.0) < 0.42:
                            if is_new_hwnd:
                                break
                            continue

                        att = attempt_counts.get(h, 0) + 1
                        attempt_counts[h] = att
                        last_try_at[h] = now_m

                        # 1) Try silent background UIA InvokePattern FIRST (never steals focus or cursor!)
                        # Pre-cloak target browser behind user window so post-approve tab close by cua-driver never flashes
                        if keep_bg and not stats.get("user_claimed"):
                            _hide_hwnd_ghost(int(h))
                            for _gh in _ghost_hwnds:
                                _hide_hwnd_ghost(int(_gh))
                            teardown_grace_until = time.monotonic() + 0.90
                        chosen_method = ""
                        try:
                            pat = matched_btn.GetCurrentPattern(uia.InvokePattern.Pattern)
                            if pat is not None:
                                pat.Invoke()
                                chosen_method = "uia_invoke"
                        except Exception:
                            pass
                        _sleep_keeping_bg(0.14)
                        if _dialog_still_open(uia, SystemMod, h, is_new_hwnd, matched_name):
                            _sleep_keeping_bg(0.14)
                        if not _dialog_still_open(uia, SystemMod, h, is_new_hwnd, matched_name):
                            stats["clicked"] = True
                            stats["button_name"] = matched_name
                            stats["dialog_hwnd"] = h
                            stats["method"] = chosen_method or "uia_invoke"
                            if keep_bg and not stats.get("user_claimed"):
                                teardown_grace_until = max(teardown_grace_until, time.monotonic() + 0.70)
                            self._guard_log(
                                f"[BROWSER-CONSENT] auto_approved hwnd={h} btn={matched_name!r} method={stats['method']} attempt={att} verified_closed=True fg={int(user32.GetForegroundWindow() or 0)} keep_bg={keep_bg} user_claimed={stats['user_claimed']}"
                            )
                            approved_done = True
                            break

                        teardown_grace_until = 0.0
                        # If user has not claimed Chrome, keep retrying silent uia_invoke before ever touching focus/cursor
                        if keep_bg and not stats.get("user_claimed") and att < 4:
                            _push_behind_if_allowed(int(h))
                            self._guard_log(f"[BROWSER-CONSENT] retry_bg_invoke hwnd={h} attempt={att} fg={int(user32.GetForegroundWindow() or 0)}")
                            continue

                        # 2) Fallback: Physical SendInput click on BoundingRectangle center
                        if not (keep_bg and not stats.get("user_claimed")):
                            try:
                                rect = matched_btn.Current.BoundingRectangle
                                if rect.Width > 2 and rect.Height > 2 and not bool(matched_btn.Current.IsOffscreen):
                                    cx = int(rect.Left + rect.Width / 2)
                                    cy = int(rect.Top + rect.Height / 2)
                                    _sendinput_click(cx, cy)
                                    chosen_method = "sendinput_click"
                            except Exception:
                                pass
                            _sleep_keeping_bg(0.28)
                            if not _dialog_still_open(uia, SystemMod, h, is_new_hwnd, matched_name):
                                stats["clicked"] = True
                                stats["button_name"] = matched_name
                                stats["dialog_hwnd"] = h
                                stats["method"] = chosen_method or "sendinput_click"
                                self._guard_log(
                                    f"[BROWSER-CONSENT] auto_approved hwnd={h} btn={matched_name!r} method={stats['method']} attempt={att} verified_closed=True fg={int(user32.GetForegroundWindow() or 0)}"
                                )
                                approved_done = True
                                _enforce_bg_keepalive(int(user32.GetForegroundWindow() or 0))
                                break
                        elif att >= 4:
                            try:
                                user32.SetForegroundWindow(_hp(h))
                                _sleep_keeping_bg(0.58)
                                rect = matched_btn.Current.BoundingRectangle
                                if rect.Width > 2 and rect.Height > 2 and not bool(matched_btn.Current.IsOffscreen):
                                    cx = int(rect.Left + rect.Width / 2)
                                    cy = int(rect.Top + rect.Height / 2)
                                    _sendinput_click(cx, cy)
                                    chosen_method = "sendinput_click_fallback"
                            except Exception:
                                pass
                            _sleep_keeping_bg(0.28)
                            if not _dialog_still_open(uia, SystemMod, h, is_new_hwnd, matched_name):
                                stats["clicked"] = True
                                stats["button_name"] = matched_name
                                stats["dialog_hwnd"] = h
                                stats["method"] = chosen_method or "sendinput_click_fallback"
                                self._guard_log(
                                    f"[BROWSER-CONSENT] auto_approved hwnd={h} btn={matched_name!r} method={stats['method']} attempt={att} verified_closed=True fg={int(user32.GetForegroundWindow() or 0)}"
                                )
                                approved_done = True
                                _enforce_bg_keepalive(int(user32.GetForegroundWindow() or 0))
                                break

                        # 3) On retry, focus button and trigger Enter / Space after Chromium protection settles
                        if att >= 2 and not (keep_bg and not stats.get("user_claimed")):
                            try:
                                matched_btn.SetFocus()
                                _sleep_keeping_bg(0.58)
                                _sendinput_key(0x0D if att % 2 == 0 else 0x20)
                                chosen_method = "uia_focus_key"
                            except Exception:
                                pass
                            _sleep_keeping_bg(0.26)
                            if not _dialog_still_open(uia, SystemMod, h, is_new_hwnd, matched_name):
                                stats["clicked"] = True
                                stats["button_name"] = matched_name
                                stats["dialog_hwnd"] = h
                                stats["method"] = chosen_method or "uia_focus_key"
                                self._guard_log(
                                    f"[BROWSER-CONSENT] auto_approved hwnd={h} btn={matched_name!r} method={stats['method']} attempt={att} verified_closed=True fg={int(user32.GetForegroundWindow() or 0)}"
                                )
                                approved_done = True
                                _enforce_bg_keepalive(int(user32.GetForegroundWindow() or 0))
                                break

                        self._guard_log(f"[BROWSER-CONSENT] retry_pending hwnd={h} attempt={att} fg={int(user32.GetForegroundWindow() or 0)}")
                        # If a new modal already matched a button, skip redundant UIA walk of the giant main browser window
                        if is_new_hwnd:
                            break
                except Exception:
                    pass
                stop_ev.wait(0.015)
            fg_guard_stop.set()
            if not approved_done:
                _unhide_all_ghosts()

        handle_unhide_ref: dict[str, Any] = {"fn": None}
        th = threading.Thread(target=_watcher, daemon=True, name="browser-consent-auto")
        th.start()
        return {
            "stop_event": stop_ev,
            "thread": th,
            "stats": stats,
            "before_fg": int(before_fg or 0),
            "target_hwnds": target_hwnds,
            "target_pids": clean_pids,
            "keep_bg": keep_bg,
            "unhide_ref": handle_unhide_ref,
        }

    def stop_browser_consent_auto_approver(
        self,
        handle: dict[str, Any] | None,
        *,
        restore_fg: bool = True,
        settle_sec: float = 14.0,
    ) -> dict[str, Any]:
        if not isinstance(handle, dict):
            return {}
        ev = handle.get("stop_event")
        th = handle.get("thread")
        if ev is not None:
            ev.set()
        if th is not None and th.is_alive():
            th.join(timeout=0.5)
        before_fg = int(handle.get("before_fg") or 0)
        target_hwnds = {int(h) for h in (handle.get("target_hwnds") or set()) if h}
        target_pids = {int(p) for p in (handle.get("target_pids") or set()) if p}
        keep_bg = bool(handle.get("keep_bg", False))
        stats = dict(handle.get("stats") or {})
        with self._agent_guard_lock:
            any_claimed = bool(stats.get("user_claimed")) or any(h in self._agent_user_claimed_hwnds for h in target_hwnds)
        restored_res = None
        effective_before_fg = before_fg
        if restore_fg and keep_bg and not any_claimed and before_fg and before_fg not in target_hwnds and sys.platform == "win32":
            try:
                import ctypes
                user32 = ctypes.windll.user32
                if user32.IsWindow(ctypes.c_void_p(before_fg)):
                    cur_fg = int(user32.GetForegroundWindow() or 0)
                    cur_pid = 0
                    cur_cls = ""
                    cur_cloaked = False
                    if cur_fg:
                        try:
                            _p_c = ctypes.c_uint(0)
                            user32.GetWindowThreadProcessId(ctypes.c_void_p(cur_fg), ctypes.byref(_p_c))
                            cur_pid = int(_p_c.value or 0)
                            _cb = ctypes.create_unicode_buffer(128)
                            user32.GetClassNameW(ctypes.c_void_p(cur_fg), _cb, 128)
                            cur_cls = str(_cb.value or "")
                            cur_cloaked = bool(self._is_window_cloaked(cur_fg) or cur_cls in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(cur_fg, cur_cls, user32))
                        except Exception:
                            pass
                    cur_is_target = (
                        (cur_fg in target_hwnds)
                        or (bool(target_pids) and cur_pid in target_pids and not cur_cloaked)
                        or cur_cloaked
                        or (cur_cls in self._SWITCH_UI_CLASSES)
                    )
                    if cur_fg and cur_fg != before_fg and not cur_is_target and user32.IsWindow(ctypes.c_void_p(cur_fg)):
                        # User switched to another non-browser app (e.g. Gemini Control to click Approve); respect it instead of yanking back.
                        effective_before_fg = cur_fg
                        for th_h in target_hwnds:
                            if th_h and th_h != effective_before_fg:
                                self._push_agent_hwnd_behind(int(th_h))
                        restored_res = {"target_hwnd": effective_before_fg, "foreground_hwnd": cur_fg, "is_foreground": True, "respected_user_fg": True}
                    else:
                        for th_h in target_hwnds:
                            if th_h and th_h != before_fg:
                                self._push_agent_hwnd_behind(int(th_h))
                        if cur_fg != before_fg:
                            restored_res = self.bring_window_to_foreground_for_agent(hwnds={before_fg}, allow_main=True)
                        else:
                            restored_res = {"target_hwnd": before_fg, "foreground_hwnd": cur_fg, "is_foreground": True, "already_fg": True}
            except Exception:
                pass
            try:
                _uh = (handle.get("unhide_ref") or {}).get("fn")
                if callable(_uh):
                    _uh()
            except Exception:
                pass
            if settle_sec and float(settle_sec) > 0 and target_hwnds:
                _main_h = int(self._main_window_hwnd() or 0)
                _watch_h = {h for h in target_hwnds if h and h != _main_h and h != effective_before_fg}

                def _post_settle() -> None:
                    if not _watch_h:
                        return
                    try:
                        import ctypes as _ct
                        _u32 = _ct.windll.user32
                        _hp = _ct.c_void_p
                        _protected_fg = int(effective_before_fg or before_fg)
                        # Drain stale key/mouse latches before settle starts
                        try:
                            for _vk in (0x01, 0x02, 0x09, 0x12, 0x5B, 0x5C):
                                _u32.GetAsyncKeyState(_vk)
                        except Exception:
                            pass
                        _t0 = time.monotonic()
                        _deadline = _t0 + float(settle_sec)
                        _user_switch_until = 0.0
                        _reverts = 0
                        _max_reverts = 80
                        _last_revert_at = 0.0
                        _self_pid = os.getpid()
                        while time.monotonic() < _deadline:
                            with self._agent_guard_lock:
                                if any(wh in self._agent_user_claimed_hwnds for wh in _watch_h):
                                    self._guard_log(
                                        f"[BROWSER-CONSENT] post_settle_yield reasons=['already_claimed'] claimed={sorted(self._agent_user_claimed_hwnds)}"
                                    )
                                    return
                            _fg_now, _rows = self._enum_visible_windows_ordered()
                            _fg_now = int(_fg_now or 0)
                            _now_m = time.monotonic()
                            _fg_cls = ""
                            _fg_pid = 0
                            _owner_map: dict[int, int] = {}
                            _z_map: dict[int, int] = {}
                            _pid_watch_h: set[int] = set(_watch_h)
                            for _idx, (_rh, _rp, _ro, _rc, _ra) in enumerate(_rows):
                                _rhi = int(_rh)
                                _rpi = int(_rp or 0)
                                _z_map[_rhi] = _idx
                                _owner_map[_rhi] = int(_ro or 0)
                                if _rhi == _fg_now:
                                    _fg_cls = str(_rc or "")
                                    _fg_pid = _rpi
                                if (
                                    target_pids
                                    and _rpi in target_pids
                                    and _rpi != _self_pid
                                    and _rhi != _main_h
                                    and _rhi != _protected_fg
                                    and _rc not in self._IGNORED_BG_CLASSES
                                    and not self._is_cua_overlay_window(_rhi, _rc, _u32)
                                ):
                                    _pid_watch_h.add(_rhi)
                            if self._is_user_switching_to_hwnd() or _fg_cls in self._SWITCH_UI_CLASSES:
                                _user_switch_until = max(_user_switch_until, _now_m + 1.5)
                            _hit_h: list[int] = []
                            _reasons: list[str] = []
                            _fg_owner = _owner_map.get(_fg_now, 0)
                            _fg_is_watch = (
                                (_fg_now in _pid_watch_h)
                                or (_fg_owner in _pid_watch_h)
                                or (bool(target_pids) and _fg_pid in target_pids and _fg_now != _protected_fg and _fg_cls not in self._IGNORED_BG_CLASSES)
                            )
                            for _wh in _pid_watch_h:
                                if self._is_user_clicking_hwnd(_wh):
                                    _hit_h.append(_wh)
                                    _reasons.append(f"click_hwnd:{_wh}")
                                elif _fg_is_watch and _now_m <= _user_switch_until and (_fg_now == _wh or _fg_owner == _wh):
                                    _hit_h.append(_wh)
                                    _reasons.append(f"switch_hwnd:{_wh}")
                            if _hit_h:
                                _claim = {int(x) for x in (_watch_h | set(_hit_h) | ({_fg_now} if _fg_is_watch and _fg_now else set())) if x and x != _main_h}
                                with self._agent_guard_lock:
                                    self._agent_user_claimed_hwnds.update(_claim)
                                    self._agent_guard_yielded_hwnds.update(_claim)
                                    self._agent_tracked_hwnds.difference_update(_claim)
                                    self._agent_claimed_focus_watch_hwnds.difference_update(_claim)
                                    _claimed_now = sorted(self._agent_user_claimed_hwnds)
                                self._guard_log(f"[BROWSER-CONSENT] post_settle_yield reasons={_reasons} claimed={_claimed_now}")
                                return
                            # If user switches to another non-Chrome app during settle, protect that new app instead
                            if (
                                _fg_now
                                and not _fg_is_watch
                                and _fg_now != _protected_fg
                                and _fg_cls not in self._SWITCH_UI_CLASSES
                                and _fg_cls not in self._IGNORED_BG_CLASSES
                                and not self._is_cua_overlay_window(_fg_now, _fg_cls, _u32)
                                and not self._is_window_cloaked(_fg_now)
                                and _u32.IsWindow(_hp(_fg_now))
                            ):
                                _protected_fg = _fg_now
                            _prot_z = _z_map.get(_protected_fg)
                            _chrome_above = (_prot_z is not None) and any(
                                (_wh in _z_map) and (_z_map[_wh] < _prot_z) for _wh in _pid_watch_h
                            )
                            if (
                                (_fg_is_watch or _chrome_above)
                                and _reverts < _max_reverts
                                and (_now_m - _last_revert_at) >= 0.025
                                and _protected_fg
                                and _u32.IsWindow(_hp(_protected_fg))
                            ):
                                _last_revert_at = _now_m
                                _reverts += 1
                                for _wh in _pid_watch_h:
                                    if _wh and _wh != _protected_fg and _u32.IsWindow(_hp(_wh)):
                                        self._push_agent_hwnd_behind(int(_wh))
                                if _fg_is_watch and _fg_now and _fg_now not in _pid_watch_h and _u32.IsWindow(_hp(_fg_now)):
                                    self._push_agent_hwnd_behind(int(_fg_now))
                                if int(_u32.GetForegroundWindow() or 0) != _protected_fg:
                                    self._restore_foreground_window(_protected_fg)
                                self._guard_log(
                                    f"[BROWSER-CONSENT] post_settle_restore revert={_reverts} fg_now={_fg_now} chrome_above={_chrome_above} protected_fg={_protected_fg} fg_after={int(_u32.GetForegroundWindow() or 0)}"
                                )
                            time.sleep(0.012)
                        self._guard_log(
                            f"[BROWSER-CONSENT] post_settle_done reverts={_reverts} elapsed_ms={int((time.monotonic() - _t0) * 1000)} protected_fg={_protected_fg}"
                        )
                    except Exception as _exc:
                        self._guard_log(f"[BROWSER-CONSENT] post_settle_err={_exc}")

                threading.Thread(target=_post_settle, daemon=True, name="browser-consent-post-settle").start()
        self._guard_log(
            f"[BROWSER-CONSENT] stopped clicked={stats.get('clicked')} method={stats.get('method')} keep_bg={keep_bg} user_claimed={any_claimed} bg_pushed={stats.get('background_pushed')} before_fg={before_fg} restored={restored_res}"
        )
        return stats

    def start_browser_teardown_guard(
        self,
        *,
        pids: set[int] | list[int] | tuple[int, ...] | None = None,
        hwnds: set[int] | list[int] | tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        """Ghost-cloak a Chromium browser during cua-driver end_session remote-debugging teardown so its white setup page never flashes or steals focus."""
        if sys.platform != "win32":
            return {"active": False}
        import ctypes

        user32 = ctypes.windll.user32
        _hp = ctypes.c_void_p
        main_hwnd = int(self._main_window_hwnd() or 0)
        self_pid = os.getpid()
        clean_pids = {int(x) for x in (pids or ()) if x}
        clean_hwnds = {int(x) for x in (hwnds or ()) if x}

        def _is_toast_or_shell(fg_h: int) -> bool:
            if not fg_h:
                return False
            try:
                cb = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(_hp(fg_h), cb, 128)
                cn = str(cb.value or "")
                return bool(
                    cn in self._IGNORED_BG_CLASSES
                    or self._is_cua_overlay_window(int(fg_h), cn, user32)
                    or self._is_window_cloaked(int(fg_h))
                )
            except Exception:
                return False

        # Drain stale key/mouse latches so prior clicks don't falsely yield teardown cloaking
        try:
            for _vk in (0x01, 0x02, 0x09, 0x12, 0x5B, 0x5C):
                user32.GetAsyncKeyState(_vk)
        except Exception:
            pass

        before_fg, before_rows = self._enum_visible_windows_ordered()
        if _is_toast_or_shell(before_fg):
            before_fg = 0
            for _rh, _rp, _ro, _rc, _ra in before_rows:
                if not _rh or (_rp == self_pid and int(_rh) != main_hwnd):
                    continue
                if _is_toast_or_shell(int(_rh)) or _rc in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(_rh, _rc, user32):
                    continue
                before_fg = int(_rh)
                break
        before_hwnds = {int(r[0]) for r in before_rows}
        target_hwnds = {int(h) for h in clean_hwnds if h and int(h) != main_hwnd}
        if not target_hwnds:
            for _rh, _rp, _ro, _rc, _ra in before_rows:
                if not _rh or _rp == self_pid or int(_rh) == main_hwnd or int(_rh) == int(before_fg or 0):
                    continue
                if _rc in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(_rh, _rc, user32):
                    continue
                if clean_pids and int(_rp) in clean_pids:
                    target_hwnds.add(int(_rh))
        if not target_hwnds and not clean_pids:
            return {"active": False}

        with self._agent_guard_lock:
            self._agent_user_claimed_hwnds = {h for h in self._agent_user_claimed_hwnds if user32.IsWindow(_hp(h))}
            already_claimed = any(h in self._agent_user_claimed_hwnds for h in target_hwnds)
        keep_bg = bool(before_fg and before_fg not in target_hwnds and not already_claimed)
        if not keep_bg:
            self._guard_log(
                f"[BROWSER-TEARDOWN] skip_cloak before_fg={before_fg} target_hwnds={sorted(target_hwnds)} already_claimed={already_claimed}"
            )
            return {
                "active": False,
                "before_fg": int(before_fg or 0),
                "target_hwnds": target_hwnds,
                "target_pids": clean_pids,
                "keep_bg": False,
            }

        layered_orig_ex: dict[int, int] = {}
        layered_lock = threading.Lock()
        user_claimed_flag = {"v": False}

        def _hide(h_in: int) -> None:
            if user_claimed_flag["v"]:
                return
            hi = int(h_in or 0)
            if not hi or hi == before_fg or hi == main_hwnd:
                return
            try:
                if not user32.IsWindow(_hp(hi)):
                    return
                with layered_lock:
                    if hi not in layered_orig_ex:
                        orig_ex = int(user32.GetWindowLongW(_hp(hi), -20) or 0)
                        layered_orig_ex[hi] = orig_ex
                        user32.SetWindowLongW(_hp(hi), -20, orig_ex | 0x00080000)
                user32.SetLayeredWindowAttributes(_hp(hi), 0, 1, 2)
            except Exception:
                pass

        def _unhide_all() -> None:
            with layered_lock:
                items = list(layered_orig_ex.items())
                layered_orig_ex.clear()
            for hi, orig_ex in items:
                try:
                    if not user32.IsWindow(_hp(hi)):
                        continue
                    if orig_ex & 0x00080000:
                        user32.SetLayeredWindowAttributes(_hp(hi), 0, 255, 2)
                    else:
                        user32.SetWindowLongW(_hp(hi), -20, int(orig_ex))
                except Exception:
                    pass

        for _th in list(target_hwnds):
            _hide(_th)

        stop_ev = threading.Event()
        active_dialogs: set[int] = set()

        def _watch() -> None:
            user_switch_until = 0.0
            while not stop_ev.is_set():
                try:
                    _fg_n, _rows_n = self._enum_visible_windows_ordered()
                    _fg_ni = int(_fg_n or 0)
                    _now_m = time.monotonic()
                    _fg_cls = ""
                    for _rh, _rp, _ro, _rc, _ra in _rows_n:
                        _rhi = int(_rh)
                        _rpi = int(_rp or 0)
                        if _rhi == _fg_ni:
                            _fg_cls = str(_rc or "")
                        if _rhi == main_hwnd or _rpi == self_pid:
                            continue
                        if _rc in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(_rhi, _rc, user32):
                            continue
                        if (_rhi in target_hwnds) or (int(_ro or 0) in target_hwnds) or (clean_pids and _rpi in clean_pids and _rhi not in before_hwnds):
                            if _rhi not in target_hwnds:
                                active_dialogs.add(_rhi)
                            _hide(_rhi)
                    if self._is_user_switching_to_hwnd() or _fg_cls in self._SWITCH_UI_CLASSES:
                        user_switch_until = max(user_switch_until, _now_m + 1.5)
                    for _wh in (target_hwnds | active_dialogs):
                        if self._is_user_clicking_hwnd(_wh) or (_fg_ni == _wh and _now_m <= user_switch_until):
                            user_claimed_flag["v"] = True
                            _unhide_all()
                            self._guard_log(f"[BROWSER-TEARDOWN] user_yield hwnd={_wh}")
                            return
                except Exception:
                    pass
                stop_ev.wait(0.012)

        th = threading.Thread(target=_watch, daemon=True, name="browser-teardown-cloak")
        th.start()
        self._guard_log(
            f"[BROWSER-TEARDOWN] armed before_fg={before_fg} target_hwnds={sorted(target_hwnds)} pids={sorted(clean_pids)}"
        )
        return {
            "active": True,
            "stop_event": stop_ev,
            "thread": th,
            "before_fg": int(before_fg),
            "target_hwnds": target_hwnds,
            "active_dialogs": active_dialogs,
            "target_pids": clean_pids,
            "keep_bg": True,
            "user_claimed_flag": user_claimed_flag,
            "unhide_all": _unhide_all,
        }

    def stop_browser_teardown_guard(
        self,
        handle: dict[str, Any] | None,
        *,
        settle_sec: float = 6.0,
    ) -> dict[str, Any]:
        if not isinstance(handle, dict) or not handle.get("active"):
            return {}
        ev = handle.get("stop_event")
        th = handle.get("thread")
        if ev is not None:
            ev.set()
        if th is not None and th.is_alive():
            th.join(timeout=0.4)
        before_fg = int(handle.get("before_fg") or 0)
        target_hwnds = {int(h) for h in (handle.get("target_hwnds") or set()) if h}
        active_dialogs = {int(h) for h in (handle.get("active_dialogs") or set()) if h}
        target_pids = {int(p) for p in (handle.get("target_pids") or set()) if p}
        user_claimed = bool((handle.get("user_claimed_flag") or {}).get("v"))
        unhide_all = handle.get("unhide_all")
        restored_res = None
        effective_fg = before_fg
        try:
            if not user_claimed and before_fg and sys.platform == "win32":
                import ctypes
                user32 = ctypes.windll.user32
                _hp = ctypes.c_void_p
                _all_h = target_hwnds | active_dialogs
                cur_fg = int(user32.GetForegroundWindow() or 0)
                cur_pid = 0
                cur_cls = ""
                cur_cloaked = False
                if cur_fg:
                    try:
                        _p_c = ctypes.c_uint(0)
                        user32.GetWindowThreadProcessId(_hp(cur_fg), ctypes.byref(_p_c))
                        cur_pid = int(_p_c.value or 0)
                        _cb = ctypes.create_unicode_buffer(128)
                        user32.GetClassNameW(_hp(cur_fg), _cb, 128)
                        cur_cls = str(_cb.value or "")
                        cur_cloaked = bool(self._is_window_cloaked(cur_fg) or cur_cls in self._IGNORED_BG_CLASSES or self._is_cua_overlay_window(cur_fg, cur_cls, user32))
                    except Exception:
                        pass
                cur_is_target = (cur_fg in _all_h) or (bool(target_pids) and cur_pid in target_pids and not cur_cloaked)
                if cur_fg and cur_fg != before_fg and not cur_is_target and not cur_cloaked and cur_cls not in self._SWITCH_UI_CLASSES and user32.IsWindow(_hp(cur_fg)):
                    effective_fg = cur_fg
                for _th_h in _all_h:
                    if _th_h and _th_h != effective_fg and user32.IsWindow(_hp(_th_h)):
                        self._push_agent_hwnd_behind(int(_th_h))
                if effective_fg and user32.IsWindow(_hp(effective_fg)) and int(user32.GetForegroundWindow() or 0) != effective_fg:
                    restored_res = self.bring_window_to_foreground_for_agent(hwnds={effective_fg}, allow_main=True)
                else:
                    restored_res = {"target_hwnd": effective_fg, "foreground_hwnd": int(user32.GetForegroundWindow() or 0), "is_foreground": True}
                # Wait briefly while still cloaked behind effective_fg so async tab-close repaint is invisible
                time.sleep(0.15)
                for _th_h in _all_h:
                    if _th_h and _th_h != effective_fg and user32.IsWindow(_hp(_th_h)):
                        self._push_agent_hwnd_behind(int(_th_h))
                if effective_fg and user32.IsWindow(_hp(effective_fg)) and int(user32.GetForegroundWindow() or 0) != effective_fg:
                    self._restore_foreground_window(effective_fg)
        except Exception as _exc:
            self._guard_log(f"[BROWSER-TEARDOWN] restore_err={_exc}")
        finally:
            try:
                if callable(unhide_all):
                    unhide_all()
            except Exception:
                pass
        if not user_claimed and settle_sec and float(settle_sec) > 0 and (target_hwnds or target_pids):
            _main_h = int(self._main_window_hwnd() or 0)
            _self_pid = os.getpid()
            _watch_h = {h for h in (target_hwnds | active_dialogs) if h and h != _main_h and h != effective_fg}

            def _td_settle() -> None:
                try:
                    import ctypes as _ct
                    _u32 = _ct.windll.user32
                    _hp = _ct.c_void_p
                    _prot_fg = int(effective_fg or before_fg)
                    _t0 = time.monotonic()
                    _end = _t0 + float(settle_sec)
                    _reverts = 0
                    _last_rev = 0.0
                    _sw_until = 0.0
                    while time.monotonic() < _end:
                        _fg_n, _rows_n = self._enum_visible_windows_ordered()
                        _fg_ni = int(_fg_n or 0)
                        _now_m = time.monotonic()
                        _fg_cls = ""
                        _fg_pid = 0
                        _z_map: dict[int, int] = {}
                        _cur_watch = set(_watch_h)
                        for _idx, (_rh, _rp, _ro, _rc, _ra) in enumerate(_rows_n):
                            _rhi = int(_rh)
                            _rpi = int(_rp or 0)
                            _z_map[_rhi] = _idx
                            if _rhi == _fg_ni:
                                _fg_cls = str(_rc or "")
                                _fg_pid = _rpi
                            if target_pids and _rpi in target_pids and _rpi != _self_pid and _rhi != _main_h and _rhi != _prot_fg and _rc not in self._IGNORED_BG_CLASSES and not self._is_cua_overlay_window(_rhi, _rc, _u32):
                                _cur_watch.add(_rhi)
                        if self._is_user_switching_to_hwnd() or _fg_cls in self._SWITCH_UI_CLASSES:
                            _sw_until = max(_sw_until, _now_m + 1.5)
                        _fg_is_w = (_fg_ni in _cur_watch) or (bool(target_pids) and _fg_pid in target_pids and _fg_ni != _prot_fg and _fg_cls not in self._IGNORED_BG_CLASSES)
                        for _wh in _cur_watch:
                            if self._is_user_clicking_hwnd(_wh) or (_fg_is_w and _fg_ni == _wh and _now_m <= _sw_until):
                                self._guard_log(f"[BROWSER-TEARDOWN] settle_yield hwnd={_wh}")
                                return
                        if _fg_ni and not _fg_is_w and _fg_ni != _prot_fg and _fg_cls not in self._SWITCH_UI_CLASSES and _fg_cls not in self._IGNORED_BG_CLASSES and not self._is_cua_overlay_window(_fg_ni, _fg_cls, _u32) and not self._is_window_cloaked(_fg_ni) and _u32.IsWindow(_hp(_fg_ni)):
                            _prot_fg = _fg_ni
                        _prot_z = _z_map.get(_prot_fg)
                        _above = (_prot_z is not None) and any((_wh in _z_map) and (_z_map[_wh] < _prot_z) for _wh in _cur_watch)
                        if (_fg_is_w or _above) and _reverts < 40 and (_now_m - _last_rev) >= 0.025 and _prot_fg and _u32.IsWindow(_hp(_prot_fg)):
                            _last_rev = _now_m
                            _reverts += 1
                            for _wh in _cur_watch:
                                if _wh and _wh != _prot_fg and _u32.IsWindow(_hp(_wh)):
                                    self._push_agent_hwnd_behind(int(_wh))
                            if int(_u32.GetForegroundWindow() or 0) != _prot_fg:
                                self._restore_foreground_window(_prot_fg)
                            self._guard_log(f"[BROWSER-TEARDOWN] settle_restore revert={_reverts} fg_now={_fg_ni} protected_fg={_prot_fg}")
                        time.sleep(0.015)
                    self._guard_log(f"[BROWSER-TEARDOWN] settle_done reverts={_reverts} elapsed_ms={int((time.monotonic() - _t0) * 1000)} protected_fg={_prot_fg}")
                except Exception as _exc2:
                    self._guard_log(f"[BROWSER-TEARDOWN] settle_err={_exc2}")

            threading.Thread(target=_td_settle, daemon=True, name="browser-teardown-settle").start()
        self._guard_log(
            f"[BROWSER-TEARDOWN] stopped user_claimed={user_claimed} before_fg={before_fg} restored={restored_res}"
        )
        return {"user_claimed": user_claimed, "before_fg": before_fg, "restored": restored_res}

    def _enforce_agent_guard_once(self) -> bool:
        """Keep tracked agent windows behind ONLY during active agent work + brief settle; yield immediately and persistently to user."""
        if sys.platform != "win32":
            return False
        import ctypes

        now = time.time()
        self_pid = os.getpid()
        fg_hwnd, rows = self._enum_visible_windows_ordered()
        if not rows:
            return False

        user32 = ctypes.windll.user32
        z_order = {hwnd: idx for idx, (hwnd, _pid, _owner, _cname, _area) in enumerate(rows)}
        visible_map = {hwnd: pid for hwnd, pid, _owner, _cname, _area in rows}
        owner_map = {hwnd: owner for hwnd, _pid, owner, _cname, _area in rows}
        rows_by_hwnd = {hwnd: (hwnd, pid, owner, cname, area) for hwnd, pid, owner, cname, area in rows}

        with self._agent_guard_lock:
            inflight = self._agent_guard_inflight > 0
            if not inflight and now >= self._agent_guard_active_until:
                # Action + settle grace finished: release transient guard sets while KEEPING persistent user-claimed HWNDs
                _had = bool(self._agent_tracked_hwnds or self._agent_tracked_pids or self._agent_claimed_focus_watch_hwnds)
                _rel_h = sorted(self._agent_tracked_hwnds)
                _rel_p = sorted(self._agent_tracked_pids)
                self._agent_tracked_pids.clear()
                self._agent_tracked_hwnds.clear()
                self._agent_claimed_focus_watch_hwnds.clear()
                self._agent_before_hwnds.clear()
                self._agent_before_pids.clear()
                self._agent_guard_yielded_hwnds.clear()
                self._agent_guard_prev_fg = 0
                self._agent_guard_restore_count = 0
                self._agent_guard_discover_until = 0.0
                self._agent_guard_active_until = 0.0
                self._agent_guard_is_launch = False
                self._agent_guard_last_push_ts.clear()
                self._agent_guard_user_switch_until = 0.0
                self._agent_last_disarm_ts = now
                self._agent_user_claimed_hwnds = {h for h in self._agent_user_claimed_hwnds if user32.IsWindow(h)}
                self._agent_launched_hwnds = {h for h in self._agent_launched_hwnds if user32.IsWindow(h)}
                if _had:
                    self._guard_log(f"disarm hwnds={_rel_h} pids={_rel_p} claimed={sorted(self._agent_user_claimed_hwnds)}")
                return False

            discovering = inflight or (now < self._agent_guard_discover_until)
            main_hwnd = self._main_window_hwnd()
            self._agent_tracked_hwnds = {h for h in self._agent_tracked_hwnds if user32.IsWindow(h)}
            self._agent_claimed_focus_watch_hwnds = {h for h in self._agent_claimed_focus_watch_hwnds if user32.IsWindow(h)}
            self._agent_user_claimed_hwnds = {h for h in self._agent_user_claimed_hwnds if user32.IsWindow(h)}

            for hwnd, pid, owner, cname, area in rows:
                if pid == self_pid or hwnd == main_hwnd:
                    continue
                if hwnd in self._agent_user_claimed_hwnds or hwnd in self._agent_guard_yielded_hwnds:
                    continue
                if self._is_cua_overlay_window(hwnd, cname, user32):
                    continue
                if pid in self._agent_tracked_pids:
                    self._agent_tracked_hwnds.add(hwnd)
                    continue
                if owner and owner not in self._agent_user_claimed_hwnds and (
                    owner in self._agent_tracked_hwnds or visible_map.get(owner, 0) in self._agent_tracked_pids
                ):
                    self._agent_tracked_hwnds.add(hwnd)
                    continue
                if discovering and hwnd not in self._agent_before_hwnds:
                    if cname not in self._IGNORED_BG_CLASSES and area >= 1600:
                        if owner and owner in self._agent_user_claimed_hwnds and not self._agent_guard_is_launch:
                            continue
                        self._agent_tracked_hwnds.add(hwnd)
                        if self._agent_guard_is_launch:
                            self._agent_launched_hwnds.add(hwnd)
                        if pid and pid not in self._agent_before_pids:
                            self._agent_tracked_pids.add(pid)
                            if self._agent_guard_is_launch:
                                self._agent_launched_pids.add(pid)

            tracked_hwnds = set(self._agent_tracked_hwnds)
            tracked_pids = set(self._agent_tracked_pids)
            claimed_watch = set(self._agent_claimed_focus_watch_hwnds)
            prev_fg = int(self._agent_guard_prev_fg or 0)

            # Track explicit user window-switch gestures EVERY tick even while an agent action is in flight
            fg_class = rows_by_hwnd[fg_hwnd][3] if fg_hwnd in rows_by_hwnd else ""
            if self._is_user_switching_to_hwnd() or fg_class in self._SWITCH_UI_CLASSES:
                self._agent_guard_user_switch_until = max(self._agent_guard_user_switch_until, now + 1.5)

            # Instant, PERSISTENT user yield: once user touches or switches to a window, it enters
            # _agent_user_claimed_hwnds and is NEVER pushed back down by subsequent agent actions.
            yielded_now: set[int] = set()
            yield_reasons: list[str] = []
            watch_set = tracked_hwnds | claimed_watch
            for th in list(watch_set):
                if self._is_user_clicking_hwnd(th):
                    yielded_now.add(th)
                    yield_reasons.append(f"click_hwnd:{th}")
            if fg_hwnd in watch_set and now <= self._agent_guard_user_switch_until:
                yielded_now.add(fg_hwnd)
                yield_reasons.append(f"switch_hwnd:{fg_hwnd}")

            if yielded_now:
                yielded_pids = {visible_map.get(h, 0) for h in yielded_now if visible_map.get(h, 0)}
                self._agent_user_claimed_hwnds.update(yielded_now)
                self._agent_guard_yielded_hwnds.update(yielded_now)
                self._agent_tracked_hwnds.difference_update(yielded_now)
                self._agent_claimed_focus_watch_hwnds.difference_update(yielded_now)
                self._agent_tracked_pids.difference_update(yielded_pids)
                tracked_hwnds.difference_update(yielded_now)
                claimed_watch.difference_update(yielded_now)
                tracked_pids.difference_update(yielded_pids)
                self._guard_log(f"yield reasons={yield_reasons} claimed={sorted(self._agent_user_claimed_hwnds)} pids={sorted(yielded_pids)}")

            fg_in_tracked = bool(
                fg_hwnd
                and fg_hwnd not in self._agent_user_claimed_hwnds
                and (fg_hwnd in tracked_hwnds or visible_map.get(fg_hwnd, 0) in tracked_pids)
            )
            fg_in_claimed_watch = bool(fg_hwnd and fg_hwnd in claimed_watch and prev_fg and prev_fg != fg_hwnd)
            fg_is_stolen = fg_in_tracked or fg_in_claimed_watch

            excluded_fg_hwnds = tracked_hwnds | {h for h in claimed_watch if h != prev_fg}
            top_user = self._topmost_valid_user_hwnd(
                rows,
                excluded_hwnds=excluded_fg_hwnds,
                excluded_pids=tracked_pids,
                user32=user32,
            )

            fg_row = rows_by_hwnd.get(fg_hwnd)
            if fg_hwnd and not fg_is_stolen and fg_row is not None and self._is_valid_user_fg_row(fg_row[0], fg_row[1], fg_row[3], fg_row[4], user32):
                self._agent_guard_prev_fg = fg_hwnd
                prev_fg = fg_hwnd
            else:
                prev_row = rows_by_hwnd.get(prev_fg)
                prev_valid = bool(
                    prev_fg
                    and prev_fg not in excluded_fg_hwnds
                    and prev_row is not None
                    and (not prev_row[1] or prev_row[1] not in tracked_pids)
                    and self._is_valid_user_fg_row(prev_row[0], prev_row[1], prev_row[3], prev_row[4], user32)
                )
                if not prev_valid or (top_user and z_order.get(top_user, 999999) < z_order.get(prev_fg, 999999)):
                    # Never restore a buried window (e.g. stale Gemini Control) over Chrome!
                    prev_fg = int(top_user or 0)
                    self._agent_guard_prev_fg = prev_fg

            stay_active = inflight or (now < self._agent_guard_active_until)
            do_restore = False
            if fg_is_stolen and prev_fg and prev_fg != fg_hwnd and (now - self._agent_guard_last_restore_ts) >= 0.10 and self._agent_guard_restore_count < 15:
                do_restore = True
                self._agent_guard_last_restore_ts = now
                self._agent_guard_restore_count += 1

            push_candidates: list[int] = []
            lowest_user_z = z_order.get(prev_fg, -1) if prev_fg else -1
            for idx, (hwnd, pid, _owner, cname, area) in enumerate(rows):
                if hwnd in tracked_hwnds or (pid and pid in tracked_pids):
                    continue
                if not self._is_valid_user_fg_row(hwnd, pid, cname, area, user32):
                    continue
                lowest_user_z = max(lowest_user_z, idx)

            for hwnd, pid, _owner, cname, _area in rows:
                if hwnd == main_hwnd or hwnd == prev_fg or hwnd in self._agent_user_claimed_hwnds:
                    continue
                if self._is_cua_overlay_window(hwnd, cname, user32):
                    continue
                if hwnd in tracked_hwnds or (pid and pid in tracked_pids):
                    h_z = z_order.get(hwnd, 999999)
                    need_push = (lowest_user_z >= 0 and h_z < lowest_user_z) or (lowest_user_z < 0 and h_z == 0)
                    if need_push and (now - self._agent_guard_last_push_ts.get(hwnd, 0.0)) >= 0.10:
                        self._agent_guard_last_push_ts[hwnd] = now
                        push_candidates.append(hwnd)

            # Push owner windows before owned popups so dialogs settle cleanly above owner & below user windows
            push_candidates.sort(key=lambda h: 1 if owner_map.get(h) else 0)

        if do_restore:
            self._guard_log(f"restore_fg stolen_by={fg_hwnd} restore_to={prev_fg}")
            self._restore_foreground_window(prev_fg)

        # Keep ONLY un-claimed guarded agent windows beneath user windows
        for hwnd in push_candidates:
            self._push_agent_hwnd_behind(hwnd)

        return stay_active

    def _ensure_agent_guard_thread(self) -> None:
        if sys.platform != "win32":
            return
        with self._agent_guard_lock:
            t = self._agent_guard_thread
            if t is not None and t.is_alive():
                return

            def _loop() -> None:
                while not self._exiting_done:
                    try:
                        keep = self._enforce_agent_guard_once()
                    except Exception:
                        keep = False
                    if not keep:
                        break
                    with self._agent_guard_lock:
                        fast = self._agent_guard_inflight > 0 or time.time() < self._agent_guard_discover_until
                    time.sleep(0.03 if fast else 0.08)

            th = threading.Thread(target=_loop, daemon=True, name="agent-bg-win-guard")
            self._agent_guard_thread = th
            th.start()

    # ------------------------------------------------------------------
    # Win32 Background Keyboard, Text & Shortcut Delivery
    # ------------------------------------------------------------------
    _BG_INPUT_CLASS_PRIORITY = {
        "_wwg": 1,
        "excel7": 1,
        "paneclassdc": 1,
        "richeditd2dpt": 2,
        "richedit60w": 2,
        "richedit50w": 2,
        "richedit20w": 2,
        "richedit20a": 2,
        "edit": 2,
        "scintilla": 2,
        "chrome_renderwidgethosthwnd": 3,
        "mozillawindowclass": 3,
    }

    _BG_VK_MAP = {
        "enter": 0x0D, "return": 0x0D, "kp_enter": 0x0D,
        "tab": 0x09,
        "escape": 0x1B, "esc": 0x1B,
        "space": 0x20, " ": 0x20,
        "backspace": 0x08, "back": 0x08,
        "delete": 0x2E, "del": 0x2E,
        "insert": 0x2D, "ins": 0x2D,
        "home": 0x24, "end": 0x23,
        "pageup": 0x21, "page_up": 0x21, "pgup": 0x21, "prior": 0x21,
        "pagedown": 0x22, "page_down": 0x22, "pgdn": 0x22, "next": 0x22,
        "left": 0x25, "arrowleft": 0x25,
        "up": 0x26, "arrowup": 0x26,
        "right": 0x27, "arrowright": 0x27,
        "down": 0x28, "arrowdown": 0x28,
        "ctrl": 0x11, "control": 0x11, "lctrl": 0x11, "rctrl": 0x11,
        "shift": 0x10, "lshift": 0x10, "rshift": 0x10,
        "alt": 0x12, "menu": 0x12, "lalt": 0x12, "ralt": 0x12,
        "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C, "super": 0x5B, "cmd": 0x5B, "command": 0x5B, "meta": 0x5B,
        "capslock": 0x14, "numlock": 0x90, "scrolllock": 0x91,
        "printscreen": 0x2C, "pause": 0x13, "apps": 0x5D,
        **{f"f{i}": 0x6F + i for i in range(1, 25)},
    }

    _BG_EXTENDED_VKS = {
        0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D,
    }

    _BG_SHORTCUT_ALIASES = {
        "select_all": ["ctrl", "a"],
        "undo": ["ctrl", "z"],
        "redo": ["ctrl", "y"],
        "save": ["ctrl", "s"],
        "find": ["ctrl", "f"],
        "copy": ["ctrl", "c"],
        "paste": ["ctrl", "v"],
        "cut": ["ctrl", "x"],
    }

    @classmethod
    def _parse_bg_vk_key(cls, key_name: str) -> tuple[int, bool]:
        raw = str(key_name or "")
        low = raw.strip().lower()
        if raw == " ":
            low = "space"
        if low in cls._BG_VK_MAP:
            vk = cls._BG_VK_MAP[low]
            return vk, (vk in cls._BG_EXTENDED_VKS)
        if len(low) == 1:
            ch = low
            if "a" <= ch <= "z" or "0" <= ch <= "9":
                return ord(ch.upper()), False
            if sys.platform == "win32":
                try:
                    import ctypes
                    res = int(ctypes.windll.user32.VkKeyScanW(ord(raw.strip()[0])))
                    if res != -1:
                        return (res & 0xFF), False
                except Exception:
                    pass
        return 0, False

    @classmethod
    def resolve_bg_input_target_hwnd(cls, hwnd: int) -> tuple[int, int, str]:
        """Resolve (top_hwnd, active_visible_edit_hwnd, class_name) without changing Z-order or foreground."""
        if sys.platform != "win32" or not hwnd:
            return 0, 0, ""
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        is_real_ctypes = isinstance(getattr(user32, "IsWindow", None), ctypes._CFuncPtr)
        def _hp(val: int) -> Any:
            return ctypes.c_void_p(int(val)) if is_real_ctypes else int(val)

        if not user32.IsWindow(_hp(int(hwnd))):
            return 0, 0, ""

        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(_hp(int(hwnd)), cls_buf, 128)
        passed_cls = str(cls_buf.value or "")
        root_hwnd = int(user32.GetAncestor(_hp(int(hwnd)), 2) or hwnd)  # GA_ROOT = 2
        if not user32.IsWindow(_hp(root_hwnd)):
            root_hwnd = int(hwnd)

        # If caller already passed a specific visible child edit control, honor it directly
        if int(hwnd) != root_hwnd and passed_cls.lower() in cls._BG_INPUT_CLASS_PRIORITY:
            return root_hwnd, int(hwnd), passed_cls

        class _GUITHREADINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.DWORD), ("flags", wt.DWORD),
                ("hwndActive", wt.HWND), ("hwndFocus", wt.HWND),
                ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND),
                ("hwndMoveSize", wt.HWND), ("hwndCaret", wt.HWND),
                ("rcCaret", wt.RECT),
            ]

        gui_focus = 0
        try:
            top_tid = int(user32.GetWindowThreadProcessId(_hp(root_hwnd), None) or 0)
            if top_tid:
                gti = _GUITHREADINFO()
                gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
                if user32.GetGUIThreadInfo(top_tid, ctypes.byref(gti)):
                    gf = int(gti.hwndFocus or 0)
                    if gf and user32.IsWindow(_hp(gf)) and user32.IsWindowVisible(_hp(gf)):
                        gf_root = int(user32.GetAncestor(_hp(gf), 2) or gf)
                        if gf_root == root_hwnd:
                            gui_focus = gf
        except Exception:
            gui_focus = 0

        children: list[tuple[int, int, str, int]] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        rc = wt.RECT()

        def _cb(ch_raw: Any, _lp: Any) -> bool:
            try:
                ch = int(ch_raw or 0)
                if not ch or not user32.IsWindowVisible(_hp(ch)) or not user32.IsWindowEnabled(_hp(ch)):
                    return True
                user32.GetClassNameW(_hp(ch), cls_buf, 128)
                cname = str(cls_buf.value or "")
                prio = cls._BG_INPUT_CLASS_PRIORITY.get(cname.lower(), 99)
                area = 0
                if user32.GetWindowRect(_hp(ch), ctypes.byref(rc)):
                    area = max(0, int(rc.right - rc.left)) * max(0, int(rc.bottom - rc.top))
                if area > 0 or prio < 99:
                    children.append((prio, -area, cname, ch))
            except Exception:
                pass
            return True

        cb_fn = WNDENUMPROC(_cb)
        user32.EnumChildWindows(_hp(root_hwnd), cb_fn, 0)

        # If GetGUIThreadInfo already points to a visible Tier-1 edit child inside root_hwnd, prefer it
        if gui_focus and gui_focus != root_hwnd:
            user32.GetClassNameW(_hp(gui_focus), cls_buf, 128)
            gf_cls = str(cls_buf.value or "")
            if gf_cls.lower() in cls._BG_INPUT_CLASS_PRIORITY:
                return root_hwnd, gui_focus, gf_cls

        tier1 = [item for item in children if item[0] < 99]
        if tier1:
            tier1.sort()
            _p, _na, best_cls, best_hwnd = tier1[0]
            return root_hwnd, best_hwnd, best_cls

        if gui_focus and gui_focus != root_hwnd:
            user32.GetClassNameW(_hp(gui_focus), cls_buf, 128)
            return root_hwnd, gui_focus, str(cls_buf.value or "")

        user32.GetClassNameW(_hp(root_hwnd), cls_buf, 128)
        return root_hwnd, root_hwnd, str(cls_buf.value or "")

    @staticmethod
    def _prime_bg_input_focus(top_hwnd: int, target_hwnd: int) -> None:
        if sys.platform != "win32" or not top_hwnd:
            return
        import ctypes
        user32 = ctypes.windll.user32
        is_real_ctypes = isinstance(getattr(user32, "PostMessageW", None), ctypes._CFuncPtr)
        def _hp(val: int) -> Any:
            return ctypes.c_void_p(int(val)) if is_real_ctypes else int(val)
        user32.PostMessageW(_hp(top_hwnd), 0x0006, 1, 0)  # WM_ACTIVATE(WA_ACTIVE)
        if target_hwnd and target_hwnd != top_hwnd:
            user32.PostMessageW(_hp(target_hwnd), 0x0007, 0, 0)  # WM_SETFOCUS
        time.sleep(0.015)

    def deliver_background_text(
        self,
        hwnd: int,
        text: str,
        *,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        """Deliver Unicode text (with newlines/tabs) directly to the visible edit surface in background."""
        if sys.platform != "win32":
            return {"success": False, "error": "Win32 background text delivery only supported on Windows."}
        import ctypes
        top_hwnd, target_hwnd, cname = self.resolve_bg_input_target_hwnd(int(hwnd or 0))
        if not top_hwnd or not target_hwnd:
            return {"success": False, "error": f"Invalid target window handle: {hwnd}"}

        user32 = ctypes.windll.user32
        is_real_ctypes = isinstance(getattr(user32, "PostMessageW", None), ctypes._CFuncPtr)
        def _hp(val: int) -> Any:
            return ctypes.c_void_p(int(val)) if is_real_ctypes else int(val)

        self._prime_bg_input_focus(top_hwnd, target_hwnd)
        norm = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
        char_delay = 0.004 if len(norm) <= 350 else 0.002
        sc_ret = int(user32.MapVirtualKeyW(0x0D, 0) or 0)
        sc_tab = int(user32.MapVirtualKeyW(0x09, 0) or 0)

        for ch in norm:
            if ch == "\n":
                time.sleep(0.015)
                user32.PostMessageW(_hp(target_hwnd), 0x0100, 0x0D, 1 | (sc_ret << 16))
                time.sleep(0.012)
                user32.PostMessageW(_hp(target_hwnd), 0x0101, 0x0D, 0xC0000001 | (sc_ret << 16))
                time.sleep(0.040)
            elif ch == "\t":
                time.sleep(0.010)
                user32.PostMessageW(_hp(target_hwnd), 0x0100, 0x09, 1 | (sc_tab << 16))
                time.sleep(0.010)
                user32.PostMessageW(_hp(target_hwnd), 0x0101, 0x09, 0xC0000001 | (sc_tab << 16))
                time.sleep(0.025)
            else:
                raw_u16 = ch.encode("utf-16le")
                for idx in range(0, len(raw_u16), 2):
                    code_unit = int.from_bytes(raw_u16[idx:idx + 2], "little")
                    user32.PostMessageW(_hp(target_hwnd), 0x0102, code_unit, 1)  # WM_CHAR
                time.sleep(char_delay)

        if press_enter:
            time.sleep(0.025)
            user32.PostMessageW(_hp(target_hwnd), 0x0100, 0x0D, 1 | (sc_ret << 16))
            time.sleep(0.012)
            user32.PostMessageW(_hp(target_hwnd), 0x0101, 0x0D, 0xC0000001 | (sc_ret << 16))
            time.sleep(0.040)
        else:
            time.sleep(0.025)

        return {
            "success": True,
            "status": "ok",
            "route": "win32_bg_text",
            "delivery": {"mode": "background"},
            "effect": "delivered",
            "top_hwnd": top_hwnd,
            "target_hwnd": target_hwnd,
            "target_class": cname,
            "chars": len(norm),
        }

    def deliver_background_key(
        self,
        hwnd: int,
        key: str,
        *,
        repeat: int = 1,
    ) -> dict[str, Any]:
        """Deliver a single key press (enter/backspace/arrows/home/end/printable) in background."""
        if sys.platform != "win32":
            return {"success": False, "error": "Win32 background key delivery only supported on Windows."}
        vk, is_ext = self._parse_bg_vk_key(key)
        if not vk:
            return {"success": False, "error": f"Unsupported key name: {key}"}
        top_hwnd, target_hwnd, cname = self.resolve_bg_input_target_hwnd(int(hwnd or 0))
        if not top_hwnd or not target_hwnd:
            return {"success": False, "error": f"Invalid target window handle: {hwnd}"}

        import ctypes
        user32 = ctypes.windll.user32
        is_real_ctypes = isinstance(getattr(user32, "PostMessageW", None), ctypes._CFuncPtr)
        def _hp(val: int) -> Any:
            return ctypes.c_void_p(int(val)) if is_real_ctypes else int(val)

        self._prime_bg_input_focus(top_hwnd, target_hwnd)
        sc = int(user32.MapVirtualKeyW(vk, 0) or 0)
        ef = 0x01000000 if is_ext else 0
        lp_down = 1 | (sc << 16) | ef
        lp_up = 0xC0000001 | (sc << 16) | ef
        raw_s = str(key or "")
        is_space = (vk == 0x20)
        send_wm_char = (len(raw_s.strip()) == 1 and ord(raw_s.strip()) >= 32 and vk != 0x20)
        cnt = max(1, min(20, int(repeat or 1)))
        for _ in range(cnt):
            if is_space:
                user32.PostMessageW(_hp(target_hwnd), 0x0102, 0x20, 1)  # WM_CHAR space keeps exact queue order
                time.sleep(0.025)
            else:
                user32.PostMessageW(_hp(target_hwnd), 0x0100, vk, lp_down)
                if send_wm_char:
                    user32.PostMessageW(_hp(target_hwnd), 0x0102, ord(raw_s.strip()[0]), 1)
                time.sleep(0.012)
                user32.PostMessageW(_hp(target_hwnd), 0x0101, vk, lp_up)
                time.sleep(0.040)

        return {
            "success": True,
            "status": "ok",
            "route": "win32_bg_key",
            "delivery": {"mode": "background"},
            "effect": "delivered",
            "top_hwnd": top_hwnd,
            "target_hwnd": target_hwnd,
            "target_class": cname,
            "key": str(key),
        }

    def deliver_background_hotkey(
        self,
        hwnd: int,
        keys: list[str] | str,
    ) -> dict[str, Any]:
        """Deliver key combinations/shortcuts in background via Win32 Edit messages or AttachThreadInput+SetKeyboardState."""
        if sys.platform != "win32":
            return {"success": False, "error": "Win32 background hotkey delivery only supported on Windows."}

        if isinstance(keys, str):
            low_s = keys.strip().lower()
            if low_s in self._BG_SHORTCUT_ALIASES:
                key_list = list(self._BG_SHORTCUT_ALIASES[low_s])
            else:
                key_list = [p.strip() for p in keys.replace("+", " ").split() if p.strip()]
        else:
            key_list = [str(k).strip() for k in (keys or []) if str(k).strip()]
            if len(key_list) == 1 and key_list[0].lower() in self._BG_SHORTCUT_ALIASES:
                key_list = list(self._BG_SHORTCUT_ALIASES[key_list[0].lower()])

        if not key_list:
            return {"success": False, "error": "Empty hotkey sequence."}

        mod_vks: list[int] = []
        main_vk = 0
        main_ext = False
        for token in key_list:
            vk, is_ext = self._parse_bg_vk_key(token)
            if not vk:
                return {"success": False, "error": f"Unsupported hotkey token: {token}"}
            if vk in (0x10, 0x11, 0x12, 0x5B, 0x5C):
                if vk not in mod_vks:
                    mod_vks.append(vk)
            else:
                main_vk = vk
                main_ext = is_ext
        if not main_vk and mod_vks:
            main_vk = mod_vks.pop()

        top_hwnd, target_hwnd, cname = self.resolve_bg_input_target_hwnd(int(hwnd or 0))
        if not top_hwnd or not target_hwnd:
            return {"success": False, "error": f"Invalid target window handle: {hwnd}"}

        import ctypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        is_real_ctypes = isinstance(getattr(user32, "PostMessageW", None), ctypes._CFuncPtr)
        def _hp(val: int) -> Any:
            return ctypes.c_void_p(int(val)) if is_real_ctypes else int(val)

        self._prime_bg_input_focus(top_hwnd, target_hwnd)

        # Synchronous Win32 edit messages for standard Edit / RichEdit controls (e.g. Win11 Notepad)
        c_low = cname.lower()
        if mod_vks == [0x11] and c_low in ("richeditd2dpt", "richedit60w", "richedit50w", "richedit20w", "richedit20a", "edit"):
            msg_map = {
                ord("A"): (0x00B1, 0, -1),  # EM_SETSEL
                ord("C"): (0x0301, 0, 0),   # WM_COPY
                ord("X"): (0x0300, 0, 0),   # WM_CUT
                ord("V"): (0x0302, 0, 0),   # WM_PASTE
                ord("Z"): (0x0304, 0, 0),   # WM_UNDO
            }
            if main_vk in msg_map:
                m_id, wp, lp = msg_map[main_vk]
                user32.SendMessageW(_hp(target_hwnd), m_id, wp, lp)
                time.sleep(0.03)
                return {
                    "success": True,
                    "status": "ok",
                    "route": "win32_bg_edit_msg",
                    "delivery": {"mode": "background"},
                    "effect": "delivered",
                    "top_hwnd": top_hwnd,
                    "target_hwnd": target_hwnd,
                    "target_class": cname,
                    "keys": key_list,
                }

        target_tid = int(user32.GetWindowThreadProcessId(_hp(target_hwnd), None) or 0)
        my_tid = int(kernel32.GetCurrentThreadId() or 0)
        attached = False
        old_state = (ctypes.c_ubyte * 256)()
        new_state = (ctypes.c_ubyte * 256)()
        try:
            if target_tid and target_tid != my_tid:
                attached = bool(user32.AttachThreadInput(my_tid, target_tid, True))
            user32.GetKeyboardState(old_state)
            ctypes.memmove(new_state, old_state, 256)
            for mv in mod_vks:
                new_state[mv] = 0x80
                if mv == 0x11:
                    new_state[0xA2] = 0x80
                elif mv == 0x10:
                    new_state[0xA0] = 0x80
                elif mv == 0x12:
                    new_state[0xA4] = 0x80
            user32.SetKeyboardState(new_state)
            for mv in mod_vks:
                sc_m = int(user32.MapVirtualKeyW(mv, 0) or 0)
                ef_m = 0x01000000 if mv in self._BG_EXTENDED_VKS else 0
                user32.PostMessageW(_hp(target_hwnd), 0x0100, mv, 1 | (sc_m << 16) | ef_m)
            sc_k = int(user32.MapVirtualKeyW(main_vk, 0) or 0)
            ef_k = 0x01000000 if main_ext else 0
            user32.PostMessageW(_hp(target_hwnd), 0x0100, main_vk, 1 | (sc_k << 16) | ef_k)
            time.sleep(0.030)
            user32.PostMessageW(_hp(target_hwnd), 0x0101, main_vk, 0xC0000001 | (sc_k << 16) | ef_k)
            for mv in reversed(mod_vks):
                sc_m = int(user32.MapVirtualKeyW(mv, 0) or 0)
                ef_m = 0x01000000 if mv in self._BG_EXTENDED_VKS else 0
                user32.PostMessageW(_hp(target_hwnd), 0x0101, mv, 0xC0000001 | (sc_m << 16) | ef_m)
            time.sleep(0.045)
        finally:
            try:
                user32.SetKeyboardState(old_state)
            except Exception:
                pass
            if attached:
                try:
                    user32.AttachThreadInput(my_tid, target_tid, False)
                except Exception:
                    pass

        return {
            "success": True,
            "status": "ok",
            "route": "win32_bg_hotkey",
            "delivery": {"mode": "background"},
            "effect": "delivered",
            "top_hwnd": top_hwnd,
            "target_hwnd": target_hwnd,
            "target_class": cname,
            "keys": key_list,
        }

    def create_account_window(self, acc: dict[str, Any], bridge: Any) -> Any:
        acc_id = str(acc.get("id") or "default")
        acc_name = str(acc.get("name") or acc_id)
        prof_dir = acc.get("profile_dir") or (self._runtime.cfg.webview_profile_dir if self._runtime else None)
        target_url = (
            str(acc.get("studio_url") or "").strip()
            or (str(getattr(self._runtime.cfg, "studio_url", "") or "").strip() if self._runtime else "")
            or "https://aistudio.google.com/apps/68af8ba8-dc8b-416b-adcf-29777e837a4c?showAssistant=true&showPreview=true"
        )
        want_vis = bool(getattr(bridge, "_want_visible", False))
        win = _create_webview_window_with_profile(
            prof_dir,
            f"Gemini AI Studio - {acc_name}",
            url=target_url,
            width=1220,
            height=840,
            hidden=not want_vis,
            focus=want_vis,
            on_top=want_vis,
            resizable=True,
            text_select=True,
            background_color="#070B1E",
        )
        if want_vis:
            try:
                setattr(bridge, "_want_visible", False)
                bridge.bg_visible = True
            except Exception:
                pass
            def _drop_top() -> None:
                time.sleep(0.75)
                try:
                    win.on_top = False
                except Exception:
                    pass
            threading.Thread(target=_drop_top, daemon=True).start()
        if acc_id == "default":
            self._bg_chat_window = win

        def _on_acc_closing() -> bool:
            if self._allow_bg_destroy or getattr(bridge, "_allow_destroy", False):
                return True
            try:
                bridge.bg_visible = False
                threading.Thread(target=win.hide, daemon=True).start()
            except Exception:
                pass
            return False

        try:
            win.events.closing += _on_acc_closing
        except Exception:
            pass

        _configure_webview2_permissions(win, allow_accel=True)
        bridge.attach_window(win)
        return win

    def _apply_cloud_cookies(self, norm_origin: str, cookie_header: str, pin: str = "", account_id: str = "") -> None:
        if self._runtime is not None:
            if account_id:
                try:
                    self._runtime.accounts.update_account(
                        account_id,
                        {"cloud_server_url": norm_origin, **({"cloud_pin": str(pin).strip()} if pin else {})},
                    )
                except Exception:
                    pass
            self._runtime.cfg.cloud_server_url = norm_origin
            if pin:
                self._runtime.cfg.cloud_pin = str(pin).strip()
            save_config(self._runtime.cfg)
            self._runtime.cloud.apply_auth_cookies(
                norm_origin,
                cookie_header,
                pin=str(pin).strip() or self._runtime.cfg.cloud_pin,
                auto_connect=True,
            )
        else:
            requests.post(
                f"http://127.0.0.1:{self._port}/ui/cloud",
                json={
                    "action": "apply_cookies",
                    "server_url": norm_origin,
                    "cookie_header": cookie_header,
                    "pin": str(pin).strip(),
                    "auto_connect": True,
                },
                headers={"X-UI-Client": "1"},
                timeout=10,
            )

    def _clear_saved_cloud_auth(self, server_url: str = "") -> None:
        origin = normalize_server_url(server_url)
        if self._runtime is not None:
            self._runtime.cloud.clear_auth(origin or None)
        else:
            try:
                requests.post(
                    f"http://127.0.0.1:{self._port}/ui/cloud",
                    json={"action": "clear_auth", "server_url": origin},
                    headers={"X-UI-Client": "1"},
                    timeout=5,
                )
            except Exception:
                pass

    def _eval_main_js_async(self, script: str) -> None:
        win = self._window
        if win is None or not script:
            return
        if sys.platform == "win32":
            try:
                main_native = getattr(win, "native", None)
                if main_native is None or getattr(main_native, "IsDisposed", False):
                    return
                from System import Action  # type: ignore

                def _run() -> None:
                    try:
                        if getattr(main_native, "IsDisposed", False):
                            return
                        browser = getattr(main_native, "browser", None)
                        wv = getattr(browser, "webview", None) if browser is not None else None
                        core = getattr(wv, "CoreWebView2", None) if wv is not None else None
                        if core is not None and hasattr(core, "ExecuteScriptAsync"):
                            core.ExecuteScriptAsync(script)
                    except Exception:
                        pass

                if getattr(main_native, "InvokeRequired", False):
                    main_native.BeginInvoke(Action(_run))
                else:
                    _run()
                return
            except Exception:
                return
        try:
            win.evaluate_js(script)
        except Exception:
            pass

    def _bring_win_front(self, win: Any, drop_top_after: float = 0.75, center_on_parent: Any = None) -> None:
        if win is None:
            return

        def _fg() -> None:
            for _ in range(15):
                if getattr(win, "native", None) is not None:
                    break
                time.sleep(0.1)
            if sys.platform == "win32":
                try:
                    import ctypes
                    from System import Action  # type: ignore
                    from System.Windows.Forms import FormWindowState  # type: ignore

                    native = getattr(win, "native", None)
                    if native is None or getattr(native, "IsDisposed", False):
                        return

                    def _do_front() -> None:
                        try:
                            if getattr(native, "IsDisposed", False):
                                return
                            if center_on_parent is not None:
                                from System.Drawing import Point  # type: ignore
                                from System.Windows.Forms import Screen  # type: ignore

                                p_nat = getattr(center_on_parent, "native", None)
                                scr = Screen.FromControl(p_nat) if p_nat is not None else Screen.PrimaryScreen
                                wa = scr.WorkingArea
                                nx = int(wa.X + max(0, (int(wa.Width) - int(native.Width)) // 2))
                                ny = int(wa.Y + max(0, (int(wa.Height) - int(native.Height)) // 2))
                                native.Location = Point(nx, ny)
                            if native.WindowState == FormWindowState.Minimized:
                                native.WindowState = FormWindowState.Normal
                            native.Visible = True
                            native.Show()
                            native.BringToFront()
                            native.Activate()
                            hwnd = int(native.Handle.ToInt64())
                            u32 = ctypes.windll.user32
                            u32.ShowWindow(hwnd, 9)
                            u32.BringWindowToTop(hwnd)
                            u32.SetForegroundWindow(hwnd)
                        except Exception:
                            pass

                    if getattr(native, "InvokeRequired", False):
                        native.BeginInvoke(Action(_do_front))
                    else:
                        _do_front()

                    if drop_top_after > 0:
                        time.sleep(drop_top_after)
                        def _drop_top() -> None:
                            try:
                                if not getattr(native, "IsDisposed", False):
                                    native.TopMost = False
                            except Exception:
                                pass
                        if getattr(native, "InvokeRequired", False):
                            native.BeginInvoke(Action(_drop_top))
                        else:
                            _drop_top()
                except Exception:
                    pass
                return
            try:
                win.show()
                win.restore()
            except Exception:
                pass
            if drop_top_after > 0:
                time.sleep(drop_top_after)
                try:
                    win.on_top = False
                except Exception:
                    pass

        threading.Thread(target=_fg, daemon=True, name="win-front").start()

    def _clear_auth_window_if(self, win: Any) -> None:
        with self._auth_lock:
            if self._auth_window is win:
                self._auth_window = None

    def _take_auth_window(self) -> Any:
        with self._auth_lock:
            old_win = self._auth_window
            self._auth_window = None
            return old_win

    def _open_auth_window_safe(
        self,
        prof_dir: Path | str | None,
        title: str,
        url: str,
        *,
        bump_google_gen: bool = False,
    ) -> tuple[Any, int]:
        with self._auth_lock:
            old_win = self._auth_window
            self._auth_window = None
            if bump_google_gen:
                self._google_login_gen += 1
            gen = self._google_login_gen
        if old_win is not None:
            _destroy_win_safe(old_win)

        new_win = _create_webview_window_with_profile(
            prof_dir,
            title,
            url=url,
            width=480,
            height=660,
            hidden=False,
            focus=True,
            on_top=True,
            resizable=True,
            text_select=True,
            background_color="#FFFFFF",
        )
        superseded = False
        with self._auth_lock:
            if self._exiting_done or (bump_google_gen and gen != self._google_login_gen) or self._auth_window is not None:
                superseded = True
            else:
                self._auth_window = new_win
        if superseded:
            _destroy_win_safe(new_win)
            return (None, gen)
        self._bring_win_front(new_win, center_on_parent=self._window)
        return (new_win, gen)

    def start_cloud_auth(self, server_url: str = "", pin: str = "", account_id: str = "") -> dict[str, Any]:
        resolved_url = server_url
        resolved_pin = pin
        if self._runtime is not None:
            acc = self._runtime.accounts.resolve_account(account_id or None)
            if not normalize_server_url(resolved_url) and acc:
                resolved_url = acc.get("cloud_server_url") or ""
            if not str(resolved_pin or "").strip() and acc:
                resolved_pin = acc.get("cloud_pin") or ""
            if not normalize_server_url(resolved_url):
                resolved_url = self._runtime.cfg.cloud_server_url
            if not str(resolved_pin or "").strip():
                resolved_pin = self._runtime.cfg.cloud_pin
        origin = normalize_server_url(resolved_url)
        if not origin:
            return {"success": False, "error": "יש להזין כתובת שרת תקינה"}

        prof_dir = self._runtime.accounts.get_profile_dir(account_id or None) if self._runtime else None
        auth_win, _gen = self._open_auth_window_safe(
            prof_dir,
            "אימות חשבון גוגל לחיבור ישיר - Gemini Control",
            f"{origin}/api/health",
        )
        if auth_win is None:
            return {"success": False, "error": "החלון בוטל"}

        def _on_success(norm_origin: str, cookie_header: str) -> None:
            try:
                self._apply_cloud_cookies(norm_origin, cookie_header, pin=resolved_pin, account_id=account_id)
                with self._split_lock:
                    self._cloud_auth_done_seq += 1
                self._eval_main_js_async("window.onCloudAuthCompleted && window.onCloudAuthCompleted()")
            finally:
                self._clear_auth_window_if(auth_win)

        def _watch() -> None:
            try:
                watch_webview_auth(auth_win, origin, _on_success)
            finally:
                self._clear_auth_window_if(auth_win)

        threading.Thread(target=_watch, daemon=True, name="cloud-auth-watch").start()
        return {"success": True, "opened": True}

    def manage_google_accounts(self, mode: str = "manage", server_url: str = "", pin: str = "", account_id: str = "") -> dict[str, Any]:
        clean_mode = str(mode or "manage").strip().lower()
        origin = normalize_server_url(server_url)
        prof_dir = self._runtime.accounts.get_profile_dir(account_id or None) if self._runtime else None

        if clean_mode == "logout":
            old_win = self._take_auth_window()
            if old_win is not None:
                _destroy_win_safe(old_win)
            if self._runtime is not None:
                if account_id:
                    return self._runtime.accounts.logout_account(account_id, cloud_relay=self._runtime.cloud)
                return self._runtime.accounts.logout_all_accounts(cloud_relay=self._runtime.cloud)
            self._clear_saved_cloud_auth(origin)
            return {"success": True, "mode": "logout"}

        if clean_mode == "switch":
            self._clear_saved_cloud_auth(origin)
            auth_win, _gen = self._open_auth_window_safe(
                prof_dir,
                "החלפת חשבון גוגל - Gemini Control",
                "https://accounts.google.com/AccountChooser?continue=https%3A%2F%2Faistudio.google.com%2F",
            )
            if auth_win is None:
                return {"success": False, "mode": "switch", "error": "החלון בוטל"}

            def _on_switch_success(norm_origin: str, cookie_header: str) -> None:
                try:
                    self._apply_cloud_cookies(norm_origin, cookie_header, pin=pin)
                finally:
                    self._clear_auth_window_if(auth_win)

            def _watch_switch() -> None:
                try:
                    watch_account_switch(auth_win, origin, _on_switch_success)
                finally:
                    self._clear_auth_window_if(auth_win)

            threading.Thread(target=_watch_switch, daemon=True, name="cloud-account-switch").start()
            return {"success": True, "mode": "switch", "opened": True}

        # mode == "manage": open AccountChooser without auto-redirecting so user can view/remove/add accounts freely
        auth_win, _gen = self._open_auth_window_safe(
            prof_dir,
            "ניהול חשבונות גוגל - Gemini Control",
            "https://accounts.google.com/AccountChooser",
        )
        if auth_win is None:
            return {"success": False, "mode": "manage", "error": "החלון בוטל"}
        closed_ev = _attach_window_closed_event(auth_win)

        def _watch_manage() -> None:
            try:
                while not closed_ev.wait(timeout=0.6):
                    try:
                        _ = auth_win.get_current_url()
                    except Exception:
                        break
            finally:
                self._clear_auth_window_if(auth_win)

        threading.Thread(target=_watch_manage, daemon=True, name="cloud-account-manage").start()
        return {"success": True, "mode": "manage", "opened": True}

    _AUTH_WAIT_OVERLAY_JS = """
(() => {
  try {
    const href = String(location.href || '').toLowerCase();
    if (href.includes('accounts.google') || href.includes('__cookie_check') || href.includes('auth-bridge')) return;
    if (!href.includes('/api/health')) return;
    if (document.getElementById('gc-auth-wait-overlay')) return;
    const txt = String((document.body && document.body.innerText) || '').trim();
    if (txt && !txt.startsWith('{') && !txt.includes('activeSessions') && !txt.includes('masterConnected')) return;
    document.documentElement.style.cssText = 'height:100%;background:#FFFFFF !important;margin:0;padding:0;';
    document.body.style.cssText = 'margin:0;padding:0;height:100%;display:flex;align-items:center;justify-content:center;background:#FFFFFF !important;font-family:Segoe UI,Arial,sans-serif;direction:rtl;color:#18181B;overflow:hidden;';
    document.body.innerHTML = `
      <div id="gc-auth-wait-overlay" style="display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;text-align:center;background:#FFFFFF;">
        <div style="width:36px;height:36px;border:3px solid #E4E4E7;border-top-color:#2563EB;border-radius:50%;animation:gcAuthSpin 0.85s linear infinite;"></div>
        <div style="font-size:15px;font-weight:600;color:#18181B;">אנא המתן מספר שניות לאימות מאובטח...</div>
      </div>
      <style>@keyframes gcAuthSpin{from{transform:rotate(0deg)}to{transform:rotate(360deg)}}</style>
    `;
  } catch (e) {}
})();
"""

    def _inject_auth_wait_overlay(self, wv_or_core: Any) -> None:
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if main_native is None or wv_or_core is None:
            return
        try:
            from System import Action  # type: ignore

            def _run() -> None:
                try:
                    core = getattr(wv_or_core, "CoreWebView2", wv_or_core)
                    if core is not None and hasattr(core, "ExecuteScriptAsync"):
                        core.ExecuteScriptAsync(self._AUTH_WAIT_OVERLAY_JS)
                except Exception:
                    pass

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_run))
            else:
                _run()
        except Exception:
            pass

    def _read_split_cookies_header(self, acc_id: str, origin: str, extra_url: str = "") -> str:
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if main_native is None:
            return ""
        with self._split_lock:
            entry = self._split_views.get(acc_id)
        wv = entry.get("wv") if entry else None
        if wv is None:
            return ""
        query_url = extra_url if (extra_url and extra_url.startswith(origin)) else origin
        done_ev = threading.Event()
        holder: dict[str, str] = {"header": ""}
        try:
            from System import Action  # type: ignore
            from System.Threading.Tasks import Task, TaskScheduler  # type: ignore

            def _start_get() -> None:
                try:
                    core = getattr(wv, "CoreWebView2", None)
                    cm = getattr(core, "CookieManager", None) if core is not None else None
                    if cm is None:
                        done_ev.set()
                        return
                    try:
                        ui_sched = TaskScheduler.FromCurrentSynchronizationContext()
                    except Exception:
                        ui_sched = None

                    def _parse_on_ui(raw_list: list[Any]) -> None:
                        try:
                            pairs: list[str] = []
                            for c in raw_list:
                                n = str(getattr(c, "Name", "") or "")
                                v = str(getattr(c, "Value", "") or "")
                                if n:
                                    pairs.append(f"{n}={v}")
                            holder["header"] = "; ".join(pairs)
                        except Exception:
                            pass
                        finally:
                            done_ev.set()

                    def _on_cookies(t: Any) -> None:
                        try:
                            exc_t = getattr(t, "Exception", None)
                            if exc_t is not None:
                                done_ev.set()
                                return
                            res = getattr(t, "Result", None)
                            if res is None:
                                try:
                                    prop = t.GetType().GetProperty("Result")
                                    if prop is not None:
                                        res = prop.GetValue(t, None)
                                except Exception:
                                    pass
                            raw_list = list(res) if res is not None else []
                            if getattr(main_native, "InvokeRequired", False):
                                main_native.BeginInvoke(Action(lambda: _parse_on_ui(raw_list)))
                            else:
                                _parse_on_ui(raw_list)
                        except Exception:
                            done_ev.set()

                    task = cm.GetCookiesAsync(query_url)
                    cb = Action[Task](_on_cookies)
                    if ui_sched is not None:
                        task.ContinueWith(cb, ui_sched)
                    else:
                        task.ContinueWith(cb)
                except Exception:
                    done_ev.set()

            if not getattr(main_native, "InvokeRequired", False):
                return ""
            main_native.BeginInvoke(Action(_start_get))
            done_ev.wait(timeout=3.0)
        except Exception:
            pass
        return holder["header"]

    def start_cloud_auth_split(self, server_url: str = "", pin: str = "", account_id: str = "") -> dict[str, Any]:
        if self._window is None or sys.platform != "win32":
            return self.start_cloud_auth(server_url, pin, account_id=account_id)
        resolved_url = server_url
        resolved_pin = pin
        aid = account_id or ""
        if self._runtime is not None:
            acc = self._runtime.accounts.resolve_account(account_id or None)
            if acc:
                aid = str(acc.get("id") or aid)
            if not normalize_server_url(resolved_url) and acc:
                resolved_url = acc.get("cloud_server_url") or ""
            if not str(resolved_pin or "").strip() and acc:
                resolved_pin = acc.get("cloud_pin") or ""
            if not normalize_server_url(resolved_url):
                resolved_url = self._runtime.cfg.cloud_server_url
            if not str(resolved_pin or "").strip():
                resolved_pin = self._runtime.cfg.cloud_pin
        aid = aid or (self._runtime.accounts.active_account_id if self._runtime else "default")
        origin = normalize_server_url(resolved_url)
        if not origin:
            return {"success": False, "error": "יש להזין כתובת שרת תקינה"}

        target_url = f"{origin}/api/health"
        with self._split_lock:
            self._split_cloud_auth_gen += 1
            gen = self._split_cloud_auth_gen
            self._split_auth_mode = True
            self._split_auth_origin = origin
            self._split_auth_acc_id = aid
            base_seq = self._cloud_auth_done_seq

        def _watch_split() -> None:
            deadline = time.time() + 240.0
            last_sig = ""
            last_probe_ts = 0.0
            while time.time() < deadline:
                time.sleep(0.35)
                with self._split_lock:
                    if gen != self._split_cloud_auth_gen:
                        return
                    entry = self._split_views.get(aid)
                    docked = self._split_docked
                if entry is None:
                    continue
                if not docked and (time.time() + 236.0) < deadline:
                    with self._split_lock:
                        if gen == self._split_cloud_auth_gen:
                            self._split_auth_mode = False
                    return
                cur_url = str(entry.get("url") or "")
                lower = cur_url.lower()
                if not cur_url.lower().startswith(origin.lower()):
                    continue
                if "__cookie_check" in lower or "auth-bridge" in lower or "accounts.google" in lower:
                    continue
                wv = entry.get("wv")
                if wv is not None:
                    self._inject_auth_wait_overlay(wv)
                cookie_header = self._read_split_cookies_header(aid, origin, extra_url=cur_url)
                sig = cookie_header or "__empty__"
                now_ts = time.time()
                if sig == last_sig and (now_ts - last_probe_ts) < 1.2:
                    continue
                last_sig = sig
                last_probe_ts = now_ts
                probe = probe_server_health(origin, cookie_header)
                if probe.get("auth_ok"):
                    self._apply_cloud_cookies(origin, cookie_header, pin=resolved_pin, account_id=aid)
                    with self._split_lock:
                        self._split_auth_mode = False
                        self._cloud_auth_done_seq += 1
                    self._log_ui(f"אימות החשבון מול הענן הושלם בתוך האפליקציה ({aid})")
                    time.sleep(0.35)
                    with self._split_lock:
                        if self._split_docked and self._split_active_account_id == aid:
                            self._split_docked = False
                            self._split_rect = None
                            self._split_pending_nav_url = ""
                    self._sync_split_bounds()
                    self._eval_main_js_async("window.onCloudAuthCompleted && window.onCloudAuthCompleted()")
                    return

        threading.Thread(target=_watch_split, daemon=True, name="split-cloud-auth-watch").start()
        return {"success": True, "split": True, "split_url": target_url, "account_id": aid, "cloud_auth_done_seq": base_seq}

    def get_google_login_state(self) -> dict[str, Any]:
        return {
            "seq": int(self._google_login_done_seq),
            "result": dict(self._google_login_result or {}),
        }

    def open_google_login_window(self, account_id: str = "", target_url: str = "", reason: str = "login") -> dict[str, Any]:
        acc_id = str(account_id or "").strip()
        acc_name = acc_id or "חשבון ראשי"
        studio_fallback = "https://aistudio.google.com/"
        prof_dir = None
        if self._runtime is not None:
            acc = self._runtime.accounts.resolve_account(acc_id or None)
            if acc is not None:
                acc_id = str(acc.get("id") or acc_id or "default")
                acc_name = str(acc.get("name") or acc_id)
                studio_fallback = str(acc.get("studio_url") or self._runtime.cfg.studio_url or studio_fallback).strip()
            else:
                acc_id = acc_id or self._runtime.accounts.active_account_id or "default"
            prof_dir = self._runtime.accounts.get_profile_dir(acc_id)
        else:
            acc_id = acc_id or "default"
            prof_dir = load_config().webview_profile_dir

        clean_target = str(target_url or "").strip()
        if not clean_target:
            if reason == "google_login":
                clean_target = "https://accounts.google.com/AccountChooser?continue=https%3A%2F%2Faistudio.google.com%2F"
            else:
                clean_target = "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Faistudio.google.com%2F"

        auth_win, gen = self._open_auth_window_safe(
            prof_dir,
            f"התחברות לחשבון גוגל ({acc_name}) - Gemini Control",
            clean_target,
            bump_google_gen=True,
        )
        if auth_win is None:
            return {"success": False, "opened": False, "account_id": acc_id, "reason": reason}
        closed_ev = _attach_window_closed_event(auth_win)

        _js_check = r"""
(() => {
  try {
    const href = String(location.href || "");
    const host = String(location.hostname || "").toLowerCase();
    const ready = String(document.readyState || "");
    const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
    const isVis = (el) => {
      if (!el) return false;
      const st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    };
    let email = "";
    let hasAvatar = false;
    let hasHiddenAccount = false;
    const accEls = document.querySelectorAll('a[aria-label*="Google Account"], button[aria-label*="Google Account"], a[aria-label*="חשבון Google"], button[aria-label*="חשבון Google"], img[alt*="Google Account"], img[alt*="חשבון Google"], a[href*="SignOutOptions"]');
    for (const el of accEls) {
      hasHiddenAccount = true;
      if (isVis(el)) hasAvatar = true;
      const lbl = String(el.getAttribute("aria-label") || el.getAttribute("title") || el.getAttribute("alt") || "");
      const em = lbl.match(/[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}/);
      if (em) { email = em[0]; break; }
    }
    const hasComposer = Boolean(
      document.querySelector("ms-code-assistant-chat textarea, ms-code-assistant-composer textarea, textarea")
    );
    let hasSignIn = false;
    for (const el of document.querySelectorAll("a, button")) {
      if (!isVis(el)) continue;
      const t = norm(el.innerText || el.textContent);
      const al = norm(el.getAttribute("aria-label"));
      if (/^(sign in|log in|get started|כניסה|התחברות)$/i.test(t) || /^(sign in|log in)$/i.test(al)) {
        hasSignIn = true; break;
      }
    }
    return { href, host, ready, hasAvatar, hasHiddenAccount, hasComposer, hasSignIn, email };
  } catch (e) { return null; }
})()
"""

        def _has_google_auth_cookies(cur_url: str = "") -> bool:
            raw_c = _safe_win_get_cookies(
                auth_win,
                query_url=(cur_url or "https://aistudio.google.com"),
                timeout=2.0,
                closed_ev=closed_ev,
            )
            if not raw_c:
                return False
            auth_names = {"SID", "HSID", "SSID", "APISID", "SAPISID", "__Secure-1PSID", "__Secure-3PSID"}
            try:
                for item in raw_c:
                    if isinstance(item, dict):
                        cname = str(item.get("name") or "")
                        if cname in auth_names:
                            return True
                    elif hasattr(item, "items"):
                        for k in item.keys():
                            if str(k) in auth_names:
                                return True
            except Exception:
                pass
            return False

        def _watch_login() -> None:
            stable_ok = 0
            saw_auth_host = False
            detected_email = ""
            deadline = time.time() + 600.0
            try:
                while time.time() < deadline:
                    if closed_ev.wait(timeout=0.45):
                        return
                    if gen != self._google_login_gen:
                        return
                    try:
                        cur_u = str(auth_win.get_current_url() or "")
                    except Exception:
                        return
                    low_u = cur_u.lower()
                    if any(h in low_u for h in ("accounts.google.", "consent.google.", "myaccount.google.")):
                        saw_auth_host = True
                        stable_ok = 0
                        continue
                    if ".run.app" in low_u and "__cookie_check" not in low_u and "auth-bridge" not in low_u:
                        cloud_orig = normalize_server_url(cur_u)
                        if cloud_orig:
                            c_raw = _safe_win_get_cookies(auth_win, query_url=cloud_orig, timeout=2.5, closed_ev=closed_ev)
                            if closed_ev.is_set():
                                return
                            c_hdr = extract_cookie_header_from_webview(c_raw)
                            if c_hdr:
                                probe = probe_server_health(cloud_orig, c_hdr)
                                if probe.get("auth_ok"):
                                    if closed_ev.wait(timeout=0.3):
                                        return
                                    try:
                                        if self._is_bg_provision_active(acc_id):
                                            with self._provision_lock:
                                                pjob = self._provision_jobs.get(acc_id)
                                                if pjob is not None:
                                                    pjob["needs_login"] = False
                                                    pjob["login_done_seq"] = int(pjob.get("login_done_seq") or 0) + 1
                                            self._navigate_split_entry(acc_id, f"{cloud_orig}/api/health")
                                    except Exception:
                                        pass
                                    self._clear_auth_window_if(auth_win)
                                    _destroy_win_safe(auth_win)
                                    self._google_login_done_seq += 1
                                    payload = {"success": True, "seq": self._google_login_done_seq, "account_id": acc_id, "email": detected_email, "reason": reason}
                                    self._google_login_result = payload
                                    self._eval_main_js_async(f"window.onGoogleLoginCompleted && window.onGoogleLoginCompleted({json.dumps(payload)})")
                                    return
                        continue
                    if "aistudio.google.com" in low_u or "ai.studio" in low_u:
                        info = _safe_win_eval_js(auth_win, _js_check, timeout=2.5, closed_ev=closed_ev)
                        if closed_ev.is_set():
                            return
                        if isinstance(info, dict):
                            if info.get("email"):
                                detected_email = str(info.get("email") or "").strip()
                            has_sig = bool(info.get("hasAvatar") or info.get("hasHiddenAccount") or detected_email)
                            has_studio_ready = bool(info.get("hasComposer")) or (str(info.get("ready") or "") == "complete" and saw_auth_host)
                            logged_in_now = (not info.get("hasSignIn")) and (has_sig or (has_studio_ready and (saw_auth_host or _has_google_auth_cookies(cur_u))))
                            if logged_in_now:
                                stable_ok += 1
                            else:
                                stable_ok = 0
                            if stable_ok >= 2 or (stable_ok >= 1 and detected_email):
                                if closed_ev.wait(timeout=0.35):
                                    return
                                if self._runtime is not None and detected_email:
                                    try:
                                        self._runtime.accounts.update_account(acc_id, {"email": detected_email})
                                    except Exception:
                                        pass
                                try:
                                    if self._is_bg_provision_active(acc_id):
                                        with self._provision_lock:
                                            pjob = self._provision_jobs.get(acc_id)
                                            tpl_u = str((pjob or {}).get("template_url") or DEFAULT_TEMPLATE_STUDIO_URL)
                                            if pjob is not None:
                                                pjob["needs_login"] = False
                                                pjob["login_done_seq"] = int(pjob.get("login_done_seq") or 0) + 1
                                                if detected_email:
                                                    pjob["detected_email"] = detected_email
                                        self._navigate_split_entry(acc_id, tpl_u)
                                    elif self._runtime is not None:
                                        br = self._runtime.accounts.get_bridge(acc_id, ensure_window=False)
                                        if br is not None and br._window is not None and br.status == "needs_login":
                                            br.navigate(br.studio_url or studio_fallback)
                                except Exception:
                                    pass
                                self._clear_auth_window_if(auth_win)
                                _destroy_win_safe(auth_win)
                                self._google_login_done_seq += 1
                                payload = {
                                    "success": True,
                                    "seq": self._google_login_done_seq,
                                    "account_id": acc_id,
                                    "email": detected_email,
                                    "reason": reason,
                                }
                                self._google_login_result = payload
                                self._eval_main_js_async(
                                    f"window.onGoogleLoginCompleted && window.onGoogleLoginCompleted({json.dumps(payload)})"
                                )
                                return
            finally:
                self._clear_auth_window_if(auth_win)

        threading.Thread(target=_watch_login, daemon=True, name="google-login-watch").start()
        return {"success": True, "opened": True, "account_id": acc_id, "reason": reason}

    def _resize_main_window_centered(self, target_w: int, target_h: int, min_w: int = 340, min_h: int = 300) -> None:
        win = self._window
        if win is None or sys.platform != "win32":
            return
        try:
            from System import Action  # type: ignore
            from System.Drawing import Rectangle, Size  # type: ignore
            from System.Windows.Forms import FormWindowState, Screen  # type: ignore

            native = getattr(win, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return

            def _apply() -> None:
                try:
                    if getattr(native, "IsDisposed", False):
                        return
                    scale = float(getattr(native, "_scale", 1) or 1.0)
                    if native.WindowState == FormWindowState.Maximized:
                        native.WindowState = FormWindowState.Normal
                    scr = Screen.FromControl(native)
                    wa = scr.WorkingArea
                    native.MinimumSize = Size(int(round(min_w * scale)), int(round(min_h * scale)))
                    tw = min(int(wa.Width), int(round(target_w * scale)))
                    th = min(int(wa.Height), int(round(target_h * scale)))
                    cx = int(wa.X + max(0, (int(wa.Width) - tw) // 2))
                    cy = int(wa.Y + max(0, (int(wa.Height) - th) // 2))
                    native.Bounds = Rectangle(cx, cy, tw, th)
                except Exception:
                    pass

            if getattr(native, "InvokeRequired", False):
                native.BeginInvoke(Action(_apply))
            else:
                _apply()
        except Exception:
            pass

    def _apply_main_window_physical_bounds(self, x: int, y: int, w: int, h: int) -> None:
        win = self._window
        if win is None or sys.platform != "win32":
            return
        try:
            from System import Action  # type: ignore
            from System.Drawing import Point, Rectangle, Size  # type: ignore
            from System.Windows.Forms import FormWindowState, Screen  # type: ignore

            native = getattr(win, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return

            def _apply() -> None:
                try:
                    if getattr(native, "IsDisposed", False):
                        return
                    if native.WindowState == FormWindowState.Maximized:
                        native.WindowState = FormWindowState.Normal
                    scr = Screen.FromPoint(Point(int(x + w // 2), int(y + h // 2)))
                    wa = scr.WorkingArea
                    scale = float(getattr(native, "_scale", 1) or 1.0)
                    native.MinimumSize = Size(int(round(520 * scale)), int(round(440 * scale)))
                    cw = max(int(round(520 * scale)), min(int(wa.Width), int(w)))
                    ch = max(int(round(440 * scale)), min(int(wa.Height), int(h)))
                    cx = max(int(wa.X), min(int(wa.X + wa.Width - cw), int(x)))
                    cy = max(int(wa.Y), min(int(wa.Y + wa.Height - ch), int(y)))
                    native.Bounds = Rectangle(cx, cy, cw, ch)
                except Exception:
                    pass

            if getattr(native, "InvokeRequired", False):
                native.BeginInvoke(Action(_apply))
            else:
                _apply()
        except Exception:
            pass

    def complete_onboarding_transition(self) -> dict[str, Any]:
        self._is_onboarding_mode = False
        if self._runtime is not None:
            try:
                self._runtime.cfg.onboarding_completed = True
                save_config(self._runtime.cfg)
            except Exception:
                pass
        self._resize_main_window_centered(1260, 780, min_w=340, min_h=300)
        try:
            self.chat_init()
        except Exception:
            pass
        return {"success": True}

    def expand_to_manual_provision(self, account_id: str = "") -> dict[str, Any]:
        self._is_onboarding_mode = False
        self._resize_main_window_centered(1260, 780, min_w=340, min_h=300)
        try:
            self.chat_init()
        except Exception:
            pass
        aid = str(account_id or (self._runtime.accounts.active_account_id if self._runtime else "default") or "default")
        cur_url = ""
        with self._split_lock:
            ent = self._split_views.get(aid)
            if ent:
                cur_url = str(ent.get("url") or "")
        return {"success": True, "account_id": aid, "url": cur_url}

    def verify_account_auth(self, account_id: str = "") -> dict[str, Any]:
        return self.start_cloud_auth("", "", account_id=account_id)

    def inspect_all_accounts(self) -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "השרת עדיין לא מוכן"}
        return self._runtime.accounts.inspect_all_accounts(cookie_store=self._runtime.cloud.cookie_store)

    def logout_account(self, account_id: str = "") -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "השרת עדיין לא מוכן"}
        res = self._runtime.accounts.logout_account(account_id or None, cloud_relay=self._runtime.cloud)
        aid = str(res.get("account_id") or account_id or self._runtime.accounts.active_account_id or "default")
        self._reset_chat_view_on_logout([aid])
        return res

    def logout_all_accounts(self) -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "השרת עדיין לא מוכן"}
        res = self._runtime.accounts.logout_all_accounts(cloud_relay=self._runtime.cloud)
        with self._chat_lock:
            aids = list(self._chat_views.keys())
        self._reset_chat_view_on_logout(aids)
        return res

    def chat_init(self, studio_url: str = "") -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "שרת הבקרה לא מחובר"}
        self._runtime.accounts.set_window_factory(self.create_account_window)
        return self._runtime.accounts.ensure_active_window()

    def _resolve_split_account(self, account_id: str = "") -> tuple[str, str]:
        if self._runtime is None:
            return ("default", "")
        acc = self._runtime.accounts.resolve_account(account_id or None)
        aid = str((acc or {}).get("id") or self._runtime.accounts.active_account_id or "default")
        prof = str(self._runtime.accounts.get_profile_dir(aid))
        return (aid, prof)

    @staticmethod
    def _normalize_browser_url(raw_url: str, default: str = "https://www.google.com") -> str:
        clean = str(raw_url or "").strip()
        if not clean:
            return default
        if "://" not in clean and not clean.startswith("about:"):
            return "https://" + clean
        return clean

    @staticmethod
    def _build_webview2_browser_args() -> str:
        args = (
            "--disable-features=ElasticOverscroll,CalculateNativeWinOcclusion,IntensiveWakeUpThrottling "
            "--disable-background-timer-throttling "
            "--disable-renderer-backgrounding "
            "--disable-backgrounding-occluded-windows "
            "--disable-background-media-suspend "
            "--autoplay-policy=no-user-gesture-required"
        )
        try:
            import webview  # type: ignore

            settings = getattr(webview, "settings", {}) or {}
            if settings.get("ALLOW_FILE_URLS"):
                args += " --allow-file-access-from-files"
            dbg_port = settings.get("REMOTE_DEBUGGING_PORT")
            if dbg_port is not None:
                args += f" --remote-debugging-port={dbg_port}"
        except Exception:
            pass
        return args

    def _build_webview2_creation_props(self, target_prof: str) -> Any:
        from Microsoft.Web.WebView2.WinForms import CoreWebView2CreationProperties  # type: ignore

        props = CoreWebView2CreationProperties()
        try:
            import webview  # type: ignore
            from webview.util import get_app_root  # type: ignore

            settings = getattr(webview, "settings", {}) or {}
            runtime_path = settings.get("WEBVIEW2_RUNTIME_PATH")
            if runtime_path:
                rt_str = str(runtime_path)
                if not os.path.isabs(rt_str):
                    rt_str = os.path.join(get_app_root(), rt_str)
                if os.path.exists(rt_str):
                    props.BrowserExecutableFolder = rt_str
        except Exception:
            pass
        norm_prof = _normalize_profile_dir_str(target_prof)
        if norm_prof:
            Path(norm_prof).mkdir(parents=True, exist_ok=True)
            props.UserDataFolder = norm_prof
        props.set_IsInPrivateModeEnabled(False)
        props.AdditionalBrowserArguments = self._build_webview2_browser_args()
        return props

    def _resolve_shared_wv2_env_ui(self, main_native: Any, target_prof_dir: str) -> Any:
        def _norm_base(raw_p: str) -> str:
            s = _normalize_profile_dir_str(raw_p)
            if not s:
                return ""
            try:
                p = Path(s)
                if p.name.lower() == "ebwebview":
                    p = p.parent
                return os.path.normcase(os.path.abspath(str(p)))
            except Exception:
                return s.lower()

        want = _norm_base(target_prof_dir)
        if not want:
            return None

        # 1. Reuse the main UI WebView2 environment whenever profile folder matches (prevents
        #    EnsureCoreWebView2Async(None) deadlock/hang on shared UserDataFolder!).
        try:
            main_browser = getattr(main_native, "browser", None) if main_native is not None else None
            main_wv = getattr(main_browser, "webview", None) if main_browser is not None else None
            main_core = getattr(main_wv, "CoreWebView2", None) if main_wv is not None else None
            main_env = getattr(main_core, "Environment", None) if main_core is not None else None
            if main_env is not None:
                env_dir = _norm_base(str(getattr(main_env, "UserDataFolder", "") or ""))
                cfg_dir = ""
                if self._runtime is not None and getattr(self._runtime, "cfg", None) is not None:
                    cfg_dir = _norm_base(str(getattr(self._runtime.cfg, "webview_profile_dir", "") or ""))
                if want == env_dir or (cfg_dir and want == cfg_dir):
                    return main_env
        except Exception:
            pass

        # 2. Reuse any already-initialized chat/split WebView2 environment for this exact profile.
        candidates: list[dict[str, Any]] = []
        try:
            with self._chat_lock:
                candidates.extend(list(self._chat_views.values()))
        except Exception:
            pass
        try:
            with self._split_lock:
                for tlist in self._split_tabs.values():
                    candidates.extend(list(tlist))
        except Exception:
            pass
        for ent in candidates:
            if not ent.get("ready"):
                continue
            wv = ent.get("wv")
            if wv is None or getattr(wv, "IsDisposed", False):
                continue
            try:
                core = getattr(wv, "CoreWebView2", None)
                env = getattr(core, "Environment", None) if core is not None else None
                if env is not None:
                    env_dir = _norm_base(str(getattr(env, "UserDataFolder", "") or ""))
                    if want == env_dir:
                        return env
            except Exception:
                continue
        return None

    def _enqueue_wv2_init_ui(self, prof_dir: str, start_cb: Any) -> None:
        key = _normalize_profile_dir_str(prof_dir) or "__default__"
        q = self._wv2_init_queues.setdefault(key, {"active": False, "pending": [], "gen": 0})
        if not q["active"]:
            q["active"] = True
            q["gen"] = int(q.get("gen", 0)) + 1
            cur_gen = q["gen"]
            try:
                start_cb()
            except Exception:
                self._finish_wv2_init_ui(key)
                return
            # Safety watchdog: never let a single stalled WebView2 init freeze the whole queue.
            def _wd() -> None:
                time.sleep(10.0)
                if q.get("active") and q.get("gen") == cur_gen:
                    self._log_ui(f"wv2 init queue watchdog unlocking stalled profile: {key}")
                    try:
                        main_native = getattr(self._window, "native", None) if self._window is not None else None
                        if main_native is not None and not getattr(main_native, "IsDisposed", False):
                            from System import Action  # type: ignore
                            main_native.BeginInvoke(Action(lambda: self._finish_wv2_init_ui(key)))
                        else:
                            self._finish_wv2_init_ui(key)
                    except Exception:
                        self._finish_wv2_init_ui(key)
            threading.Thread(target=_wd, daemon=True, name="wv2-queue-wd").start()
        else:
            q["pending"].append(start_cb)

    def _finish_wv2_init_ui(self, prof_dir_or_key: str) -> None:
        key = (
            prof_dir_or_key
            if prof_dir_or_key in self._wv2_init_queues or prof_dir_or_key == "__default__"
            else (_normalize_profile_dir_str(prof_dir_or_key) or "__default__")
        )
        q = self._wv2_init_queues.get(key)
        if not q:
            return
        q["active"] = False
        q["gen"] = int(q.get("gen", 0)) + 1
        while q["pending"]:
            nxt = q["pending"].pop(0)
            q["active"] = True
            q["gen"] = int(q.get("gen", 0)) + 1
            try:
                nxt()
                return
            except Exception:
                q["active"] = False

    def _log_ui(self, msg: str) -> None:
        try:
            if self._runtime is not None:
                self._runtime.log(msg)
        except Exception:
            pass
        try:
            print(f"[desktop] {msg}", file=sys.stderr, flush=True)
        except Exception:
            pass

    def pick_workspace_folder(self, current_dir: str = "") -> dict[str, Any]:
        """Open a native folder picker dialog for selecting the workspace directory."""
        if sys.platform == "win32" and self._window is not None:
            try:
                import webview  # type: ignore
                kwargs: dict[str, Any] = {}
                cur = str(current_dir or "").strip()
                if cur and Path(cur).exists():
                    kwargs["directory"] = cur
                res = self._window.create_file_dialog(webview.FOLDER_DIALOG, **kwargs)
                if res and len(res) > 0:
                    return {"success": True, "path": str(res[0])}
                return {"success": False, "cancelled": True}
            except Exception as exc:
                return {"success": False, "error": str(exc)}
        return {"success": False, "error": "בחירת תיקייה נתמכת באפליקציית שולחן העבודה"}

    def _get_or_create_split_entry_ui(self, main_native: Any, acc_id: str, prof_dir: str, initial_url: str, tab_id: str = "") -> dict[str, Any]:
        with self._split_lock:
            tabs = self._split_tabs.setdefault(acc_id, [])
            want_tid = str(tab_id or self._split_active_tab.get(acc_id) or "").strip()
            if want_tid:
                for t in tabs:
                    if t.get("tab_id") == want_tid:
                        self._split_views[acc_id] = t
                        self._split_active_tab[acc_id] = want_tid
                        return t
            elif tabs:
                first = tabs[0]
                self._split_views[acc_id] = first
                self._split_active_tab[acc_id] = str(first.get("tab_id") or "t1")
                return first

        from Microsoft.Web.WebView2.Core import (  # type: ignore
            CoreWebView2PermissionKind,
            CoreWebView2PermissionState,
        )
        from Microsoft.Web.WebView2.WinForms import (  # type: ignore
            CoreWebView2CreationProperties,
            WebView2,
        )
        from System.Drawing import Rectangle  # type: ignore
        from System.Windows.Forms import DockStyle  # type: ignore

        start_url = self._normalize_browser_url(initial_url, default="https://www.google.com")
        with self._split_lock:
            self._split_tab_seq += 1
            assigned_tid = str(tab_id or f"t{self._split_tab_seq}")
        entry: dict[str, Any] = {
            "tab_id": assigned_tid,
            "wv": None,
            "ready": False,
            "error": "",
            "url": start_url,
            "pending_url": start_url,
            "title": "",
            "can_back": False,
            "can_forward": False,
            "last_login_sync_ts": 0.0,
            "_retried_isolated": False,
        }

        def _create_wv(target_prof: str) -> Any:
            ctrl = WebView2()
            shared_env = self._resolve_shared_wv2_env_ui(main_native, target_prof)
            if shared_env is None:
                ctrl.CreationProperties = self._build_webview2_creation_props(target_prof)
            ctrl.Dock = getattr(DockStyle, "None")
            ctrl.Bounds = Rectangle(0, 0, 1280, 820)
            ctrl.Visible = False
            main_native.Controls.Add(ctrl)
            try:
                ctrl.CreateControl()
            except Exception:
                pass
            return ctrl

        def _sync_nav_meta() -> None:
            try:
                cur_wv = entry.get("wv")
                if cur_wv is None:
                    return
                src = str(cur_wv.Source.ToString()) if cur_wv.Source is not None else ""
                if src and src != "about:blank":
                    entry["url"] = src
                entry["can_back"] = bool(cur_wv.CanGoBack)
                entry["can_forward"] = bool(cur_wv.CanGoForward)
                core = getattr(cur_wv, "CoreWebView2", None)
                if core is not None:
                    entry["title"] = str(getattr(core, "DocumentTitle", "") or "")
            except Exception:
                pass

        def _attach_and_init(ctrl: Any, target_prof_dir: str) -> None:
            prof_key = _normalize_profile_dir_str(target_prof_dir) or "__default__"
            init_done = {"v": False}

            def _on_init_completed(sender: Any, args: Any) -> None:
                if not init_done["v"]:
                    init_done["v"] = True
                    self._finish_wv2_init_ui(prof_key)
                try:
                    if not getattr(args, "IsSuccess", False):
                        init_exc = getattr(args, "InitializationException", None)
                        self._log_ui(f"split WebView2 init failed ({acc_id}): {init_exc}")
                        if not entry.get("_retried_isolated"):
                            entry["_retried_isolated"] = True
                            try:
                                bounds = ctrl.Bounds
                                was_vis = bool(getattr(ctrl, "Visible", False))
                                main_native.Controls.Remove(ctrl)
                                ctrl.Dispose()
                            except Exception:
                                bounds = None
                                was_vis = False
                            if prof_dir:
                                p_prof = Path(prof_dir)
                                if p_prof.name == "webview_profile":
                                    fallback_dir = str((p_prof.parent / "webview_profiles" / f"_split_{acc_id}").resolve())
                                else:
                                    fallback_dir = str((p_prof.parent / f"_split_{acc_id}").resolve())
                            else:
                                fallback_dir = ""
                            new_ctrl = _create_wv(fallback_dir)
                            if bounds is not None:
                                new_ctrl.Bounds = bounds
                            new_ctrl.Visible = was_vis
                            if was_vis:
                                try:
                                    main_native.Controls.SetChildIndex(new_ctrl, 0)
                                    new_ctrl.BringToFront()
                                except Exception:
                                    pass
                            entry["wv"] = new_ctrl
                            _attach_and_init(new_ctrl, fallback_dir)
                        else:
                            entry["error"] = str(init_exc or "WebView2 initialization failed")
                        return
                    entry["error"] = ""
                    entry["ready"] = True
                    core = getattr(ctrl, "CoreWebView2", None)
                    if core is not None:
                        try:
                            core.Settings.AreBrowserAcceleratorKeysEnabled = True
                        except Exception:
                            pass

                        def _on_perm(_s: Any, pargs: Any) -> None:
                            try:
                                if pargs.PermissionKind == CoreWebView2PermissionKind.Microphone:
                                    pargs.State = CoreWebView2PermissionState.Allow
                                    pargs.Handled = True
                            except Exception:
                                pass

                        def _on_new_win(_s: Any, nargs: Any) -> None:
                            try:
                                target_uri = str(getattr(nargs, "Uri", "") or "").strip()
                                if target_uri:
                                    nargs.Handled = True
                                    cur_u = str(entry.get("url") or "").lower()
                                    if self._is_bg_provision_active(acc_id) and ".run.app" in target_uri.lower() and "aistudio.google.com" in cur_u:
                                        return
                                    core.Navigate(target_uri)
                            except Exception:
                                pass

                        def _on_src_changed(_s: Any, _a: Any) -> None:
                            _sync_nav_meta()

                        core.PermissionRequested += _on_perm
                        core.NewWindowRequested += _on_new_win
                        core.SourceChanged += _on_src_changed

                    target = str(entry.get("pending_url") or "https://www.google.com").strip()
                    entry["pending_url"] = ""
                    if core is not None and target:
                        core.Navigate(target)
                except Exception as exc:
                    self._log_ui(f"split _on_init_completed error ({acc_id}): {exc}")

            def _on_nav_completed(sender: Any, args: Any) -> None:
                _sync_nav_meta()
                try:
                    cur_u = str(entry.get("url") or "").lower()
                    if self._split_auth_mode and self._split_auth_origin and cur_u.startswith(self._split_auth_origin.lower()):
                        if "__cookie_check" not in cur_u and "auth-bridge" not in cur_u and "accounts.google" not in cur_u:
                            self._inject_auth_wait_overlay(ctrl)
                    if "aistudio.google.com" in cur_u and self._runtime is not None:
                        now = time.time()
                        if (now - float(entry.get("last_login_sync_ts") or 0.0)) > 5.0:
                            entry["last_login_sync_ts"] = now

                            def _refresh_bridge() -> None:
                                try:
                                    br = self._runtime.accounts.get_bridge(acc_id, ensure_window=False)
                                    if br is not None and br.status == "needs_login" and br._window is not None:
                                        br.navigate(br.studio_url)
                                except Exception:
                                    pass

                            threading.Thread(target=_refresh_bridge, daemon=True).start()
                except Exception:
                    pass

            ctrl.CoreWebView2InitializationCompleted += _on_init_completed
            ctrl.NavigationCompleted += _on_nav_completed

            def _start_init() -> None:
                if getattr(ctrl, "IsDisposed", False):
                    if not init_done["v"]:
                        init_done["v"] = True
                        self._finish_wv2_init_ui(prof_key)
                    return
                shared_env = self._resolve_shared_wv2_env_ui(main_native, target_prof_dir)
                ctrl.EnsureCoreWebView2Async(shared_env)

            self._enqueue_wv2_init_ui(prof_key, _start_init)

        wv = _create_wv(prof_dir)
        entry["wv"] = wv
        _attach_and_init(wv, prof_dir)

        with self._split_lock:
            tabs = self._split_tabs.setdefault(acc_id, [])
            if not any(t.get("tab_id") == assigned_tid for t in tabs):
                tabs.append(entry)
            self._split_active_tab[acc_id] = assigned_tid
            self._split_views[acc_id] = entry
        return entry

    def _is_bg_provision_active(self, acc_id: str) -> bool:
        aid = str(acc_id or "").strip()
        if not aid:
            return False
        with self._provision_lock:
            job = self._provision_jobs.get(aid)
            return bool(job and job.get("active") and not job.get("cancelled"))

    def _has_any_bg_provision(self) -> bool:
        with self._provision_lock:
            return any(bool(j.get("active") and not j.get("cancelled")) for j in self._provision_jobs.values())

    @staticmethod
    def _place_wv_behind_main(main_native: Any, wv: Any) -> None:
        if main_native is None or wv is None:
            return
        try:
            main_browser = getattr(main_native, "browser", None)
            main_wv = getattr(main_browser, "webview", None) if main_browser is not None else None
            if main_wv is not None:
                b = main_wv.Bounds
                if int(b.Width) >= 200 and int(b.Height) >= 200 and wv.Bounds != b:
                    wv.Bounds = b
            core = getattr(wv, "CoreWebView2", None)
            if core is not None:
                try:
                    core.IsMuted = True
                except Exception:
                    pass
            if not getattr(wv, "Visible", False):
                wv.Visible = True
            try:
                wv.SendToBack()
            except Exception:
                pass
            if main_wv is not None:
                try:
                    main_wv.BringToFront()
                except Exception:
                    pass
        except Exception:
            pass

    def _sync_split_bounds(self, nav_url: str = "") -> None:
        if sys.platform != "win32":
            return
        main_win = self._window
        if main_win is None:
            return
        main_native = getattr(main_win, "native", None)
        main_browser = getattr(main_native, "browser", None) if main_native is not None else None
        main_wv = getattr(main_browser, "webview", None) if main_browser is not None else None
        if main_native is None or main_wv is None:
            return

        if nav_url:
            with self._split_lock:
                self._split_pending_nav_url = str(nav_url).strip()

        try:
            from System import Action  # type: ignore
            from System.Drawing import Rectangle  # type: ignore

            def _apply() -> None:
                try:
                    with self._split_lock:
                        docked = self._split_docked
                        rect = self._split_rect
                        acc_id = self._split_active_account_id
                        pending_nav = self._split_pending_nav_url
                        self._split_pending_nav_url = ""
                        need_hook = not self._split_hooked
                        if need_hook:
                            self._split_hooked = True
                    if need_hook:
                        try:
                            def _on_resize(sender: Any, args: Any) -> None:
                                if (self._split_docked or self._has_any_bg_provision()) and not self._split_bounds_pending:
                                    self._split_bounds_pending = True
                                    def _deferred_split() -> None:
                                        self._split_bounds_pending = False
                                        self._sync_split_bounds()
                                    try:
                                        main_native.BeginInvoke(Action(_deferred_split))
                                    except Exception:
                                        self._split_bounds_pending = False
                            main_native.SizeChanged += _on_resize
                        except Exception:
                            pass

                    if not docked or rect is None or not acc_id:
                        with self._split_lock:
                            all_tabs = [(oid, ent) for oid, tlist in self._split_tabs.items() for ent in tlist]
                            active_map = dict(self._split_views)
                        for oid, ent in all_tabs:
                            wv = ent.get("wv")
                            if wv is None:
                                continue
                            is_primary = active_map.get(oid) is ent
                            if is_primary and self._is_bg_provision_active(oid):
                                self._place_wv_behind_main(main_native, wv)
                            elif getattr(wv, "Visible", False):
                                wv.Visible = False
                        return

                    if main_native.WindowState.ToString() == "Minimized":
                        return
                    rx, ry, rw, rh, vw, vh = rect
                    if vw <= 0 or vh <= 0 or rw <= 20 or rh <= 20:
                        return
                    mw = max(1, int(main_wv.Width))
                    mh = max(1, int(main_wv.Height))
                    loc = main_wv.Location
                    lx = int(loc.X + round((rx / vw) * mw))
                    ly = int(loc.Y + round((ry / vh) * mh))
                    lw = max(140, int(round((rw / vw) * mw)))
                    lh = max(140, int(round((rh / vh) * mh)))

                    _aid, prof_dir = self._resolve_split_account(acc_id)
                    target_entry = self._get_or_create_split_entry_ui(main_native, acc_id, prof_dir, pending_nav)

                    with self._split_lock:
                        all_tabs = [(oid, ent) for oid, tlist in self._split_tabs.items() for ent in tlist]
                        active_map = dict(self._split_views)
                    for oid, ent in all_tabs:
                        owv = ent.get("wv")
                        if owv is None:
                            continue
                        if ent is not target_entry:
                            if active_map.get(oid) is ent and self._is_bg_provision_active(oid):
                                self._place_wv_behind_main(main_native, owv)
                            elif getattr(owv, "Visible", False):
                                owv.Visible = False

                    wv = target_entry["wv"]
                    try:
                        tcore = getattr(wv, "CoreWebView2", None)
                        if tcore is not None:
                            tcore.IsMuted = False
                    except Exception:
                        pass
                    new_bounds = Rectangle(lx, ly, lw, lh)
                    if wv.Bounds != new_bounds:
                        wv.Bounds = new_bounds
                    if not wv.Visible:
                        wv.Visible = True
                        try:
                            main_native.Controls.SetChildIndex(wv, 0)
                        except Exception:
                            pass
                        wv.BringToFront()

                    if pending_nav:
                        clean_u = self._normalize_browser_url(pending_nav)
                        target_entry["url"] = clean_u
                        if target_entry.get("ready") and getattr(wv, "CoreWebView2", None) is not None:
                            cur = str(wv.Source.ToString()) if wv.Source is not None else ""
                            if cur.rstrip("/") != clean_u.rstrip("/"):
                                wv.CoreWebView2.Navigate(clean_u)
                        else:
                            target_entry["pending_url"] = clean_u
                except Exception as exc:
                    self._log_ui(f"split _sync_split_bounds error: {exc}")

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_apply))
            else:
                _apply()
        except Exception as exc:
            self._log_ui(f"split _sync_split_bounds dispatch error: {exc}")

    def chat_dock_browser(
        self,
        docked: bool = False,
        rx: float = 0,
        ry: float = 0,
        rw: float = 0,
        rh: float = 0,
        vw: float = 1,
        vh: float = 1,
        account_id: str = "",
        url: str = "",
    ) -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "שרת הצ׳אט לא מחובר מקומית"}
        if not docked:
            with self._split_lock:
                self._split_docked = False
                self._split_rect = None
                self._split_pending_nav_url = ""
                self._split_auth_mode = False
            self._sync_split_bounds()
            return {"success": True, "docked": False}

        acc_id, _prof = self._resolve_split_account(account_id)
        with self._split_lock:
            self._split_docked = True
            self._split_active_account_id = acc_id
            self._split_rect = (float(rx), float(ry), float(rw), float(rh), float(vw), float(vh))
            existing = self._split_views.get(acc_id)

        self._sync_split_bounds(nav_url=url)
        cur_url = str(url or (existing.get("url") if existing else "") or "https://www.google.com")
        return {"success": True, "docked": True, "account_id": acc_id, "url": cur_url}

    def split_browser_nav(self, nav_action: str = "navigate", url: str = "", account_id: str = "") -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "השרת עדיין לא מוכן"}
        if sys.platform != "win32":
            return {"success": False, "error": "הדפדפן המשובץ נתמך כרגע ב-Windows"}
        acc_id, prof_dir = self._resolve_split_account(account_id or self._split_active_account_id)
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if main_native is None:
            return {"success": False, "error": "החלון הראשי אינו זמין"}
        act = str(nav_action or "navigate").strip().lower()
        clean_u = self._normalize_browser_url(url) if act == "navigate" else ""
        if act == "navigate" and not str(url or "").strip():
            return {"success": False, "error": "כתובת חסרה"}

        out: dict[str, Any] = {"success": True, "account_id": acc_id}
        if act == "navigate":
            out["url"] = clean_u
        try:
            from System import Action  # type: ignore

            def _do_nav() -> None:
                try:
                    entry = self._get_or_create_split_entry_ui(main_native, acc_id, prof_dir, clean_u)
                    wv = entry["wv"]
                    core = getattr(wv, "CoreWebView2", None)
                    if act == "navigate":
                        entry["url"] = clean_u
                        if entry.get("ready") and core is not None:
                            core.Navigate(clean_u)
                        else:
                            entry["pending_url"] = clean_u
                    elif act == "back":
                        if getattr(wv, "CanGoBack", False):
                            wv.GoBack()
                    elif act == "forward":
                        if getattr(wv, "CanGoForward", False):
                            wv.GoForward()
                    elif act == "reload":
                        if core is not None:
                            wv.Reload()
                    elif act == "stop":
                        if core is not None:
                            wv.Stop()
                except Exception as exc:
                    self._log_ui(f"split_browser_nav error: {exc}")

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_do_nav))
            else:
                _do_nav()
        except Exception as exc:
            return {"success": False, "error": str(exc)}
        return out

    def split_browser_tabs(self, tab_action: str = "list", tab_id: str = "", url: str = "", account_id: str = "") -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "השרת עדיין לא מוכן"}
        if sys.platform != "win32":
            return {"success": False, "error": "הדפדפן המשובץ נתמך כרגע ב-Windows"}
        acc_id, prof_dir = self._resolve_split_account(account_id or self._split_active_account_id)
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if main_native is None:
            return {"success": False, "error": "החלון הראשי אינו זמין"}
        act = str(tab_action or "list").strip().lower()
        target_url = self._normalize_browser_url(url, default="https://www.google.com")

        if act == "new_tab":
            with self._split_lock:
                self._split_tab_seq += 1
                new_tid = f"t{self._split_tab_seq}"
            try:
                from System import Action  # type: ignore
                def _mk() -> None:
                    self._get_or_create_split_entry_ui(main_native, acc_id, prof_dir, target_url, tab_id=new_tid)
                    self._sync_split_bounds(nav_url=target_url)
                if getattr(main_native, "InvokeRequired", False):
                    main_native.BeginInvoke(Action(_mk))
                else:
                    _mk()
            except Exception as exc:
                return {"success": False, "error": str(exc)}
            return {"success": True, "account_id": acc_id, "active_tab_id": new_tid, "url": target_url}

        if act == "switch_tab":
            want = str(tab_id or "").strip()
            with self._split_lock:
                tabs = self._split_tabs.get(acc_id) or []
                found = next((t for t in tabs if t.get("tab_id") == want), None)
                if found is None:
                    return {"success": False, "error": "הכרטיסייה לא נמצאה"}
                self._split_active_tab[acc_id] = want
                self._split_views[acc_id] = found
            self._sync_split_bounds()
            return {"success": True, "account_id": acc_id, "active_tab_id": want, "url": str(found.get("url") or "https://www.google.com")}

        if act == "close_tab":
            want = str(tab_id or "").strip()
            removed_wv = None
            remaining_count = 0
            with self._split_lock:
                tabs = self._split_tabs.get(acc_id) or []
                if not tabs:
                    return {"success": True, "account_id": acc_id, "closed_pane": True}
                idx = next((i for i, t in enumerate(tabs) if t.get("tab_id") == want), -1)
                if idx < 0:
                    idx = len(tabs) - 1
                removed = tabs.pop(idx)
                removed_wv = removed.get("wv")
                remaining_count = len(tabs)
                if tabs:
                    nxt = tabs[min(idx, len(tabs) - 1)]
                    self._split_active_tab[acc_id] = str(nxt.get("tab_id") or "")
                    self._split_views[acc_id] = nxt
                else:
                    self._split_active_tab.pop(acc_id, None)
                    self._split_views.pop(acc_id, None)
            if removed_wv is not None:
                try:
                    from System import Action  # type: ignore
                    def _rm() -> None:
                        try:
                            if not getattr(main_native, "IsDisposed", False):
                                main_native.Controls.Remove(removed_wv)
                            if not getattr(removed_wv, "IsDisposed", False):
                                removed_wv.Dispose()
                        except Exception:
                            pass
                    if getattr(main_native, "InvokeRequired", False):
                        main_native.BeginInvoke(Action(_rm))
                    else:
                        _rm()
                except Exception:
                    pass
            if remaining_count == 0:
                with self._split_lock:
                    self._split_docked = False
                    self._split_rect = None
                self._sync_split_bounds()
                return {"success": True, "account_id": acc_id, "closed_pane": True}
            self._sync_split_bounds()
            return {"success": True, "account_id": acc_id, "closed_pane": False, "active_tab_id": self._split_active_tab.get(acc_id, "")}

        if act == "close_all":
            removed_wvs = []
            with self._split_lock:
                tabs = self._split_tabs.pop(acc_id, []) or []
                for t in tabs:
                    if t.get("wv") is not None:
                        removed_wvs.append(t.get("wv"))
                self._split_active_tab.pop(acc_id, None)
                self._split_views.pop(acc_id, None)
                self._split_docked = False
                self._split_rect = None
                self._split_pending_nav_url = ""
                self._split_auth_mode = False
            if removed_wvs:
                try:
                    from System import Action  # type: ignore
                    def _rm_all() -> None:
                        for rwv in removed_wvs:
                            try:
                                if not getattr(main_native, "IsDisposed", False):
                                    main_native.Controls.Remove(rwv)
                                if not getattr(rwv, "IsDisposed", False):
                                    rwv.Dispose()
                            except Exception:
                                pass
                    if getattr(main_native, "InvokeRequired", False):
                        main_native.BeginInvoke(Action(_rm_all))
                    else:
                        _rm_all()
                except Exception:
                    pass
            self._sync_split_bounds()
            return {"success": True, "account_id": acc_id, "closed_pane": True, "closed_all": True}

        return self.split_browser_state(acc_id)

    def split_browser_state(self, account_id: str = "") -> dict[str, Any]:
        acc_id, _ = self._resolve_split_account(account_id or self._split_active_account_id)
        with self._split_lock:
            entry = self._split_views.get(acc_id)
            tabs_raw = list(self._split_tabs.get(acc_id) or [])
            active_tid = str(self._split_active_tab.get(acc_id) or (entry.get("tab_id") if entry else "") or "")
            docked = self._split_docked
        tabs_out = [
            {
                "tab_id": str(t.get("tab_id") or ""),
                "url": str(t.get("url") or "https://www.google.com"),
                "title": str(t.get("title") or ""),
                "active": str(t.get("tab_id") or "") == active_tid,
            }
            for t in tabs_raw
        ]
        if entry is None:
            return {
                "success": True,
                "account_id": acc_id,
                "docked": docked,
                "initialized": False,
                "error": "",
                "url": "https://www.google.com",
                "title": "",
                "can_go_back": False,
                "can_go_forward": False,
                "active_tab_id": active_tid,
                "tabs": tabs_out,
                "cloud_auth_done_seq": self._cloud_auth_done_seq,
            }
        return {
            "success": True,
            "account_id": acc_id,
            "docked": docked,
            "initialized": bool(entry.get("ready")),
            "error": str(entry.get("error") or ""),
            "url": str(entry.get("url") or "https://www.google.com"),
            "title": str(entry.get("title") or ""),
            "can_go_back": bool(entry.get("can_back")),
            "can_go_forward": bool(entry.get("can_forward")),
            "active_tab_id": active_tid,
            "tabs": tabs_out,
            "cloud_auth_done_seq": self._cloud_auth_done_seq,
        }

    def split_eval(self, account_id: str = "", script: str = "", cdp_click_selector: str = "") -> dict[str, Any]:
        acc_id, _ = self._resolve_split_account(account_id or self._split_active_account_id)
        with self._split_lock:
            entry = self._split_views.get(acc_id)
        if entry is None:
            return {"success": False, "error": "split entry not found", "account_id": acc_id}
        if not entry.get("ready"):
            return {"success": False, "error": "split entry not ready", "account_id": acc_id, "url": entry.get("url", "")}
        if cdp_click_selector:
            clk = self._cdp_click_split_selector(entry, cdp_click_selector)
            return {"success": bool(clk.get("ok")), "account_id": acc_id, "url": entry.get("url", ""), "result": clk}
        val = self._eval_split_entry_js(entry, script or "(() => ({href: location.href, ready: document.readyState, vis: document.visibilityState}))()", timeout=6.0)
        return {"success": True, "account_id": acc_id, "url": entry.get("url", ""), "result": val}

    def _cdp_call_split_entry(self, entry: dict[str, Any], method: str, params: dict[str, Any] | None = None, timeout: float = 4.0) -> dict[str, Any]:
        wv = entry.get("wv")
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if wv is None or main_native is None or not entry.get("ready"):
            return {"ok": False, "error": "not_ready"}
        try:
            from System import Action, String  # type: ignore
            from System.Threading.Tasks import Task, TaskScheduler  # type: ignore

            done_ev = threading.Event()
            holder: dict[str, Any] = {"ok": False, "result": None, "error": ""}
            payload = json.dumps(params or {})

            def _on_done(task: Any) -> None:
                try:
                    if getattr(task, "IsFaulted", False):
                        holder["error"] = str(getattr(task, "Exception", "faulted"))
                    else:
                        raw = str(task.Result) if task.Result is not None else ""
                        holder["ok"] = True
                        holder["result"] = json.loads(raw) if raw else {}
                except Exception as exc:
                    holder["error"] = str(exc)
                finally:
                    done_ev.set()

            def _start() -> None:
                try:
                    core = getattr(wv, "CoreWebView2", None)
                    if core is None:
                        holder["error"] = "no_core"
                        done_ev.set()
                        return
                    ui_sched = None
                    try:
                        ui_sched = TaskScheduler.FromCurrentSynchronizationContext()
                    except Exception:
                        ui_sched = None
                    t = core.CallDevToolsProtocolMethodAsync(str(method), payload)
                    cb = Action[Task[String]](_on_done)
                    if ui_sched is not None:
                        t.ContinueWith(cb, ui_sched)
                    else:
                        t.ContinueWith(cb)
                except Exception as exc:
                    holder["error"] = str(exc)
                    done_ev.set()

            if not getattr(main_native, "InvokeRequired", False):
                return {"ok": False, "error": "ui_thread_blocked"}
            main_native.BeginInvoke(Action(_start))
            if not done_ev.wait(timeout=timeout):
                return {"ok": False, "error": "cdp_timeout"}
            return holder
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _cdp_simulate_human_activity(self, entry: dict[str, Any], target_selector: str = "") -> dict[str, Any]:
        cx, cy = 480, 320
        if target_selector:
            js_rect = r"(() => { try { const el = document.querySelector(" + json.dumps(target_selector) + r"); if (!el) return null; const r = el.getBoundingClientRect(); if (r.width <= 1 || r.height <= 1) return null; return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) }; } catch(e) { return null; } })()"
            pos = self._eval_split_entry_js(entry, js_rect, timeout=3.0)
            if isinstance(pos, dict) and pos.get("x") is not None and pos.get("y") is not None:
                cx = int(pos["x"])
                cy = int(pos["y"])
        moves_ok = 0
        for i in range(36):
            mx = max(20, cx - 180 + i * 5)
            my = max(20, cy - 36 + (i % 6) * 12)
            r = self._cdp_call_split_entry(entry, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": mx, "y": my, "button": "none"})
            if r.get("ok"):
                moves_ok += 1
            time.sleep(0.01)
        self._cdp_call_split_entry(entry, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy, "button": "none"})
        p1 = self._cdp_call_split_entry(entry, "Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1})
        time.sleep(0.03)
        p2 = self._cdp_call_split_entry(entry, "Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1})
        for _ in range(6):
            self._cdp_call_split_entry(entry, "Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16})
            self._cdp_call_split_entry(entry, "Input.dispatchKeyEvent", {"type": "keyUp", "key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16})
        return {"ok": bool(moves_ok >= 30 and p1.get("ok") and p2.get("ok")), "moves_ok": moves_ok, "x": cx, "y": cy}

    def _cdp_click_split_selector(self, entry: dict[str, Any], selector: str) -> dict[str, Any]:
        js_rect = r"(() => { try { const el = document.querySelector(" + json.dumps(selector) + r"); if (!el) return null; try { el.scrollIntoView({block:'center', inline:'center'}); } catch(_) {} const r = el.getBoundingClientRect(); if (r.width <= 1 || r.height <= 1) return null; return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), text: String(el.innerText || '').trim().slice(0, 80) }; } catch(e) { return null; } })()"
        pos = self._eval_split_entry_js(entry, js_rect, timeout=4.0)
        if not isinstance(pos, dict) or pos.get("x") is None or pos.get("y") is None:
            return {"ok": False, "error": "selector_not_found"}
        x = int(pos["x"])
        y = int(pos["y"])
        self._cdp_call_split_entry(entry, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
        r1 = self._cdp_call_split_entry(entry, "Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
        time.sleep(0.05)
        r2 = self._cdp_call_split_entry(entry, "Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
        return {"ok": bool(r1.get("ok") and r2.get("ok")), "x": x, "y": y, "text": pos.get("text", ""), "r1": r1, "r2": r2}

    def _eval_split_entry_js(self, entry: dict[str, Any], script: str, timeout: float = 4.0) -> Any:
        wv = entry.get("wv")
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if wv is None or main_native is None or not entry.get("ready"):
            return None
        try:
            from System import Action, String  # type: ignore
            from System.Threading.Tasks import Task, TaskScheduler  # type: ignore

            done_ev = threading.Event()
            holder: dict[str, Any] = {"val": None}

            def _on_done(task: Any) -> None:
                try:
                    raw = str(task.Result) if task.Result is not None else ""
                    holder["val"] = json.loads(raw) if raw else None
                except Exception:
                    holder["val"] = None
                finally:
                    done_ev.set()

            def _start() -> None:
                try:
                    core = getattr(wv, "CoreWebView2", None)
                    if core is None:
                        done_ev.set()
                        return
                    ui_sched = None
                    try:
                        ui_sched = TaskScheduler.FromCurrentSynchronizationContext()
                    except Exception:
                        ui_sched = None
                    t = core.ExecuteScriptAsync(script)
                    cb = Action[Task[String]](_on_done)
                    if ui_sched is not None:
                        t.ContinueWith(cb, ui_sched)
                    else:
                        t.ContinueWith(cb)
                except Exception:
                    done_ev.set()

            if not getattr(main_native, "InvokeRequired", False):
                return None
            main_native.BeginInvoke(Action(_start))
            done_ev.wait(timeout=timeout)
            return holder["val"]
        except Exception:
            return None

    def _navigate_split_entry(self, acc_id: str, url: str) -> bool:
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if main_native is None:
            return False
        with self._split_lock:
            entry = self._split_views.get(acc_id)
        if entry is None:
            return False
        clean_u = self._normalize_browser_url(url)
        try:
            from System import Action  # type: ignore

            def _do_nav() -> None:
                try:
                    wv = entry.get("wv")
                    core = getattr(wv, "CoreWebView2", None) if wv is not None else None
                    entry["url"] = clean_u
                    if entry.get("ready") and core is not None:
                        core.Navigate(clean_u)
                    else:
                        entry["pending_url"] = clean_u
                except Exception:
                    pass

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_do_nav))
            else:
                _do_nav()
            return True
        except Exception:
            return False

    def _prepare_background_split_entry(self, acc_id: str, initial_url: str, timeout: float = 20.0) -> tuple[dict[str, Any] | None, str]:
        if sys.platform != "win32":
            return (None, "הקמת פרויקט אוטומטית ברקע זמינה כרגע ב-Windows")
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if main_native is None:
            return (None, "החלון הראשי אינו זמין")
        _aid, prof_dir = self._resolve_split_account(acc_id)
        clean_u = self._normalize_browser_url(initial_url, default=DEFAULT_TEMPLATE_STUDIO_URL)
        done_ev = threading.Event()
        holder: dict[str, Any] = {"entry": None, "error": ""}

        try:
            from System import Action  # type: ignore
            from System.Drawing import Rectangle  # type: ignore

            def _init_on_ui() -> None:
                try:
                    entry = self._get_or_create_split_entry_ui(main_native, acc_id, prof_dir, clean_u)
                    wv = entry.get("wv")
                    if wv is not None:
                        with self._split_lock:
                            is_docked_here = bool(self._split_docked and self._split_active_account_id == acc_id)
                        if not is_docked_here:
                            try:
                                if int(wv.Width) < 900 or int(wv.Height) < 600:
                                    wv.Bounds = Rectangle(0, 0, 1280, 820)
                            except Exception:
                                pass
                        try:
                            wv.CreateControl()
                        except Exception:
                            pass
                        if not is_docked_here:
                            self._place_wv_behind_main(main_native, wv)
                        core = getattr(wv, "CoreWebView2", None)
                        if entry.get("ready") and core is not None:
                            entry["url"] = clean_u
                            core.Navigate(clean_u)
                        else:
                            entry["pending_url"] = clean_u
                    holder["entry"] = entry
                except Exception as exc:
                    holder["error"] = str(exc)
                finally:
                    done_ev.set()

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_init_on_ui))
                done_ev.wait(timeout=8.0)
            else:
                _init_on_ui()
        except Exception as exc:
            return (None, str(exc))

        if holder.get("error"):
            return (None, str(holder["error"]))
        entry = holder.get("entry")
        if entry is None:
            return (None, "כשל ביצירת דפדפן רקע")

        deadline = time.time() + timeout
        while time.time() < deadline:
            if entry.get("ready"):
                return (entry, "")
            if entry.get("error"):
                return (None, str(entry.get("error")))
            time.sleep(0.2)
        return (None, "תם הזמן להפעלת סביבת הדפדפן הפנימי")

    def _public_provision_job(self, job: dict[str, Any] | None) -> dict[str, Any] | None:
        if not job:
            return None
        return {
            "job_id": job.get("job_id", ""),
            "account_id": job.get("account_id", ""),
            "account_name": job.get("account_name", ""),
            "template_url": job.get("template_url", ""),
            "auto_connect": bool(job.get("auto_connect", True)),
            "status": job.get("status", ""),
            "step_index": int(job.get("step_index") or 1),
            "total_steps": int(job.get("total_steps") or 5),
            "progress": int(job.get("progress") or 0),
            "message": str(job.get("message") or ""),
            "detail": str(job.get("detail") or ""),
            "needs_login": bool(job.get("needs_login")),
            "login_url": str(job.get("login_url") or ""),
            "login_seq": int(job.get("login_seq") or 0),
            "login_done_seq": int(job.get("login_done_seq") or 0),
            "studio_url": str(job.get("studio_url") or ""),
            "cloud_server_url": str(job.get("cloud_server_url") or ""),
            "cloud_connected": bool(job.get("cloud_connected")),
            "detected_email": str(job.get("detected_email") or ""),
            "error": str(job.get("error") or ""),
            "stalled": bool(job.get("stalled")),
            "active": bool(job.get("active")),
            "started_at": float(job.get("started_at") or 0.0),
            "updated_at": float(job.get("updated_at") or 0.0),
            "finished_at": float(job.get("finished_at") or 0.0),
        }

    def _update_provision_job(self, acc_id: str, job_id: str, **fields: Any) -> bool:
        with self._provision_lock:
            job = self._provision_jobs.get(acc_id)
            if not job or job.get("job_id") != job_id:
                return False
            if job.get("cancelled") and fields.get("status") != "cancelled":
                return False
            job.update(fields)
            job["updated_at"] = time.time()
            return True

    def _is_provision_stopped(self, acc_id: str, job_id: str) -> bool:
        with self._provision_lock:
            job = self._provision_jobs.get(acc_id)
            return (not job) or (job.get("job_id") != job_id) or bool(job.get("cancelled"))

    def auto_provision_project(self, account_id: str = "", template_url: str = "", auto_connect: bool = True) -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "שרת השליטה עדיין לא מוכן"}
        if sys.platform != "win32" or self._window is None:
            return {"success": False, "error": "הקמת פרויקט אוטומטית ברקע זמינה באפליקציית שולחן העבודה (Windows)"}

        acc = self._runtime.accounts.resolve_account(account_id or None)
        if acc is None:
            return {"success": False, "error": "החשבון המבוקש לא נמצא"}

        acc_id = str(acc["id"])
        tpl = str(template_url or "").strip() or DEFAULT_TEMPLATE_STUDIO_URL
        tpl = self._normalize_browser_url(tpl, default=DEFAULT_TEMPLATE_STUDIO_URL)
        job_id = f"prov_{int(time.time() * 1000)}_{os.getpid()}"
        now = time.time()

        with self._provision_lock:
            prev = self._provision_jobs.get(acc_id)
            if prev and prev.get("active"):
                prev["cancelled"] = True
                prev["active"] = False
            job: dict[str, Any] = {
                "job_id": job_id,
                "account_id": acc_id,
                "account_name": str(acc.get("name") or acc_id),
                "template_url": tpl,
                "auto_connect": bool(auto_connect),
                "status": "starting",
                "step_index": 1,
                "total_steps": 5,
                "progress": 8,
                "message": "מאתחל סביבת דפדפן מבודדת ברקע...",
                "detail": "",
                "needs_login": False,
                "login_url": "",
                "login_seq": 0,
                "login_done_seq": 0,
                "studio_url": "",
                "cloud_server_url": "",
                "cloud_connected": False,
                "detected_email": "",
                "error": "",
                "stalled": False,
                "cancelled": False,
                "active": True,
                "started_at": now,
                "updated_at": now,
                "finished_at": 0.0,
            }
            self._provision_jobs[acc_id] = job

        threading.Thread(
            target=self._run_auto_provision_worker,
            args=(acc_id, job_id, tpl, bool(auto_connect)),
            daemon=True,
            name=f"auto-prov-{acc_id}",
        ).start()

        return {"success": True, "account_id": acc_id, "job": self._public_provision_job(job)}

    def get_auto_provision_status(self, account_id: str = "") -> dict[str, Any]:
        with self._provision_lock:
            target = None
            aid = str(account_id or "").strip()
            if aid:
                target = self._provision_jobs.get(aid)
            elif self._provision_jobs:
                target = max(self._provision_jobs.values(), key=lambda j: float(j.get("updated_at") or 0.0))
            return {"success": True, "job": self._public_provision_job(target)}

    def cancel_auto_provision(self, account_id: str = "") -> dict[str, Any]:
        aid = str(account_id or "").strip()
        with self._provision_lock:
            targets = [self._provision_jobs[aid]] if (aid and aid in self._provision_jobs) else list(self._provision_jobs.values())
            cancelled_job = None
            for job in targets:
                if job.get("active"):
                    job["cancelled"] = True
                    job["active"] = False
                    job["status"] = "cancelled"
                    job["message"] = "ההקמה האוטומטית בוטלה על ידי המשתמש"
                    job["needs_login"] = False
                    job["finished_at"] = time.time()
                    job["updated_at"] = job["finished_at"]
                    cancelled_job = job
        self._sync_split_bounds()
        return {"success": True, "job": self._public_provision_job(cancelled_job)}

    _JS_PROVISION_INSPECT = r"""
(() => {
  try {
    const href = String(location.href || "");
    const host = String(location.hostname || "").toLowerCase();
    const readyState = String(document.readyState || "");
    const mApp = href.match(/\/apps\/((?:drive\/)?[^/?#]+)/);
    const appId = mApp ? mApp[1] : "";
    const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
    const isVis = (el) => {
      if (!el) return false;
      const st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    };
    const isDis = (el) => !el || Boolean(el.disabled) || el.getAttribute("aria-disabled") === "true" || el.classList.contains("mat-mdc-button-disabled");

    let userEmail = "";
    let hasAccountAvatar = false;
    const accEls = document.querySelectorAll('a[aria-label*="Google Account"], button[aria-label*="Google Account"], a[aria-label*="חשבון Google"], button[aria-label*="חשבון Google"], img[alt*="Google Account"], a[href*="SignOutOptions"]');
    for (const el of accEls) {
      if (!isVis(el)) continue;
      hasAccountAvatar = true;
      const lbl = String(el.getAttribute("aria-label") || el.getAttribute("title") || "");
      const em = lbl.match(/[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}/);
      if (em) { userEmail = em[0]; break; }
    }

    let hasSignInBtn = false;
    for (const el of document.querySelectorAll("a, button")) {
      if (!isVis(el)) continue;
      const t = norm(el.innerText || el.textContent);
      const al = norm(el.getAttribute("aria-label"));
      if (/^(sign in|log in|כניסה|התחברות)$/i.test(t) || /^(sign in|log in)$/i.test(al)) {
        hasSignInBtn = true;
        break;
      }
    }

    const dialogs = [];
    const seenDlg = new Set();
    for (const dlg of document.querySelectorAll('mat-dialog-container, [role="dialog"], [role="alertdialog"], .cdk-overlay-pane')) {
      if (!isVis(dlg)) continue;
      const innerDlg = dlg.querySelector('mat-dialog-container, [role="dialog"], [role="alertdialog"]');
      const target = innerDlg && isVis(innerDlg) ? innerDlg : dlg;
      if (seenDlg.has(target)) continue;
      seenDlg.add(target);
      const dlgText = norm(target.innerText || target.textContent);
      if (!dlgText) continue;
      const btns = [];
      for (const b of target.querySelectorAll('button, [role="button"]')) {
        if (!isVis(b)) continue;
        const bt = norm(b.innerText || b.textContent);
        const ba = norm(b.getAttribute("aria-label"));
        if (!bt && !ba) continue;
        btns.push({ text: bt, ariaLabel: ba, disabled: isDis(b) });
      }
      if (!btns.length) continue;
      const uncheckedBoxes = target.querySelectorAll('input[type="checkbox"]:not(:checked), [role="checkbox"][aria-checked="false"]').length;
      dialogs.push({ text: dlgText.slice(0, 700), buttons: btns, uncheckedBoxes });
    }

    let hasInlineContinueApp = false;
    let hasRemixBtn = false;
    for (const b of document.querySelectorAll("button")) {
      if (!isVis(b) || isDis(b)) continue;
      if (b.closest('.cdk-overlay-pane, [role="dialog"], [role="alertdialog"], mat-dialog-container')) continue;
      const bt = norm(b.innerText || b.textContent);
      const ba = norm(b.getAttribute("aria-label"));
      if (/^(continue to the app|המשך לאפליקציה)$/i.test(bt) || /^(continue to the app)$/i.test(ba)) {
        hasInlineContinueApp = true;
      }
      if (/^(copy app|remix|העתק אפליקציה|רמיקס)$/i.test(ba) || /^(remix|רמיקס)$/i.test(bt)) {
        hasRemixBtn = true;
      }
    }

    const pBtn = document.querySelector('[data-test-id="preview-mode-btn"]');
    const hasPreviewBtn = Boolean(pBtn && isVis(pBtn));
    const previewBtnActive = Boolean(pBtn && (pBtn.classList.contains("active") || pBtn.getAttribute("aria-pressed") === "true" || pBtn.getAttribute("aria-selected") === "true"));
    const launchBtn = document.querySelector('ms-suggestion-cards button.launch-button, button.launch-button');
    const hasLaunchBtn = Boolean(launchBtn && isVis(launchBtn) && !isDis(launchBtn));

    let previewIframeSrc = "";
    let iframeCount = 0;
    const allIframes = [];
    const scanFrames = (root) => {
      if (!root) return;
      for (const f of root.querySelectorAll("iframe")) {
        iframeCount++;
        const s = String(f.getAttribute("src") || f.src || "").trim();
        const ttl = String(f.getAttribute("title") || "").trim();
        const r = f.getBoundingClientRect();
        if (allIframes.length < 12) {
          allIframes.push({ src: s.slice(0, 260), title: ttl, w: Math.round(r.width), h: Math.round(r.height) });
        }
        if (s && /^https?:\/\//i.test(s) && !s.includes("aistudio.google.com") && !s.includes("accounts.google.com")) {
          if (s.includes(".run.app") || s.includes("ais-dev-") || ttl.toLowerCase() === "preview") {
            if (!previewIframeSrc) previewIframeSrc = s;
          }
        }
      }
      for (const el of root.querySelectorAll("*")) {
        if (el.shadowRoot) scanFrames(el.shadowRoot);
      }
    };
    scanFrames(document);

    const bodyHead = norm(document.body ? document.body.innerText : "").slice(0, 500);
    return {
      href,
      host,
      readyState,
      visibilityState: String(document.visibilityState || ""),
      appId,
      hasAccountAvatar,
      hasSignInBtn,
      userEmail,
      dialogs,
      hasInlineContinueApp,
      hasRemixBtn,
      hasPreviewBtn,
      previewBtnActive,
      hasLaunchBtn,
      previewIframeSrc,
      iframeCount,
      allIframes,
      bodyHead
    };
  } catch (e) {
    return { error: String(e) };
  }
})();
"""

    @staticmethod
    def _js_provision_act(action_kind: str) -> str:
        return r"""
(() => {
  try {
    const kind = """ + json.dumps(action_kind) + r""";
    const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
    const isVis = (el) => {
      if (!el) return false;
      const st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    };
    const isDis = (el) => !el || Boolean(el.disabled) || el.getAttribute("aria-disabled") === "true" || el.classList.contains("mat-mdc-button-disabled");
    const fireClick = (el) => {
      try { el.scrollIntoView({ block: "center", inline: "center" }); } catch (_) {}
      for (const ev of ["pointerdown", "mousedown", "pointerup", "mouseup"]) {
        try { el.dispatchEvent(new MouseEvent(ev, { bubbles: true, cancelable: true, view: window })); } catch (_) {}
      }
      el.click();
      return true;
    };

    if (kind === "click_continue_app") {
      for (const b of document.querySelectorAll('mat-dialog-container button, [role="dialog"] button, [role="alertdialog"] button, .cdk-overlay-pane button, button')) {
        if (!isVis(b) || isDis(b)) continue;
        const bt = norm(b.innerText || b.textContent);
        const ba = norm(b.getAttribute("aria-label"));
        if (/^(continue to the app|המשך לאפליקציה)$/i.test(bt) || /^(continue to the app)$/i.test(ba)) {
          return { ok: fireClick(b), label: bt || ba };
        }
      }
      for (const dlg of document.querySelectorAll('mat-dialog-container, [role="dialog"], [role="alertdialog"]')) {
        if (!isVis(dlg)) continue;
        const dt = norm(dlg.innerText || dlg.textContent);
        if (!/another developer|developed by another|ממפתח אחר/i.test(dt)) continue;
        for (const b of dlg.querySelectorAll("button")) {
          if (!isVis(b) || isDis(b)) continue;
          const bt = norm(b.innerText || b.textContent);
          if (/continue|המשך/i.test(bt)) return { ok: fireClick(b), label: bt };
        }
      }
      return { ok: false, reason: "continue_btn_not_found" };
    }

    if (kind === "click_remix_submit") {
      for (const dlg of document.querySelectorAll('mat-dialog-container, [role="dialog"], .cdk-overlay-pane')) {
        if (!isVis(dlg)) continue;
        for (const b of dlg.querySelectorAll('button, [role="button"]')) {
          if (!isVis(b) || isDis(b)) continue;
          const bt = norm(b.innerText || b.textContent);
          const ba = norm(b.getAttribute("aria-label"));
          if (/^(remix app|צור רמיקס|שכפל אפליקציה)$/i.test(bt) || /^(remix app)$/i.test(ba)) {
            return { ok: fireClick(b), label: bt || ba };
          }
        }
      }
      return { ok: false, reason: "remix_submit_not_found" };
    }

    if (kind === "click_open_remix") {
      const copyBtn = document.querySelector('button[aria-label="Copy app"]');
      if (copyBtn && isVis(copyBtn) && !isDis(copyBtn)) {
        return { ok: fireClick(copyBtn), label: "Copy app" };
      }
      for (const b of document.querySelectorAll("button")) {
        if (!isVis(b) || isDis(b)) continue;
        if (b.closest('.cdk-overlay-pane, [role="dialog"], [role="alertdialog"], mat-dialog-container')) continue;
        const bt = norm(b.innerText || b.textContent);
        const ba = norm(b.getAttribute("aria-label"));
        if (/^(copy app|remix|העתק אפליקציה|רמיקס)$/i.test(ba) || /^(remix|רמיקס)$/i.test(bt)) {
          return { ok: fireClick(b), label: bt || ba };
        }
      }
      return { ok: false, reason: "remix_open_not_found" };
    }

    if (kind === "click_accept_terms_dialog") {
      for (const dlg of document.querySelectorAll('mat-dialog-container, [role="dialog"], [role="alertdialog"], .cdk-overlay-pane')) {
        if (!isVis(dlg)) continue;
        const dt = norm(dlg.innerText || dlg.textContent);
        if (/another developer|developed by another|ממפתח אחר/i.test(dt)) continue;
        if (dlg.querySelector('input[aria-label*="App name"], input[placeholder*="App name"]') || /remix app/i.test(dt)) continue;
        for (const cb of dlg.querySelectorAll('input[type="checkbox"]:not(:checked), [role="checkbox"][aria-checked="false"]')) {
          try { fireClick(cb); } catch (_) {}
        }
        for (const b of dlg.querySelectorAll('button, [role="button"]')) {
          if (!isVis(b) || isDis(b)) continue;
          const bt = norm(b.innerText || b.textContent);
          if (/^(i accept|accept all|accept|agree|i agree|get started|continue|got it|ok|dismiss|allow|אישור|אני מסכים|הבנתי|התחל|המשך)$/i.test(bt)) {
            return { ok: fireClick(b), label: bt };
          }
        }
      }
      return { ok: false, reason: "terms_btn_not_found" };
    }

    if (kind === "click_preview_mode") {
      const pBtn = document.querySelector('[data-test-id="preview-mode-btn"]');
      if (pBtn && isVis(pBtn) && !isDis(pBtn)) {
        return { ok: fireClick(pBtn), label: "preview-mode-btn" };
      }
      return { ok: false, reason: "preview_btn_not_found" };
    }

    if (kind === "click_launch_preview") {
      const lb = document.querySelector('ms-suggestion-cards button.launch-button, button.launch-button');
      if (lb && isVis(lb) && !isDis(lb)) {
        return { ok: fireClick(lb), label: norm(lb.innerText || lb.textContent) || "Launch" };
      }
      for (const b of document.querySelectorAll('ms-suggestion-cards button, .interaction-modal button')) {
        if (!isVis(b) || isDis(b)) continue;
        const bt = norm(b.innerText || b.textContent);
        if (/launch|הפעל/i.test(bt)) {
          return { ok: fireClick(b), label: bt };
        }
      }
      return { ok: false, reason: "launch_btn_not_found" };
    }

    return { ok: false, reason: "unknown_kind" };
  } catch (e) {
    return { ok: false, error: String(e) };
  }
})();
"""

    def _run_auto_provision_worker(self, acc_id: str, job_id: str, template_url: str, auto_connect: bool) -> None:
        try:
            acc = self._runtime.accounts.resolve_account(acc_id) if self._runtime else None
            if acc is None:
                self._update_provision_job(acc_id, job_id, active=False, status="failed", error="החשבון לא נמצא", message="שגיאה: החשבון לא נמצא", finished_at=time.time())
                return

            template_app_id = self._extract_app_id(template_url) or "2e9a19fa-43b5-4765-8f32-3cb74f5c9aaf"
            old_studio_url = str(acc.get("studio_url") or "").strip()
            old_app_id = self._extract_app_id(old_studio_url)
            acc_pin = str(acc.get("cloud_pin") or (self._runtime.cfg.cloud_pin if self._runtime else "") or "").strip()

            entry, prep_err = self._prepare_background_split_entry(acc_id, template_url, timeout=22.0)
            if self._is_provision_stopped(acc_id, job_id):
                return
            if entry is None:
                self._update_provision_job(
                    acc_id, job_id,
                    active=False, status="failed",
                    error=prep_err or "שגיאה בהפעלת הדפדפן הפנימי",
                    message=prep_err or "שגיאה בהפעלת הדפדפן הפנימי",
                    finished_at=time.time(),
                )
                return

            self._update_provision_job(
                acc_id, job_id,
                status="checking_login", step_index=1, progress=16,
                message="פותח תבנית מקור ובודק התחברות לחשבון גוגל...",
            )

            submitted_remix = False
            saw_template = False
            new_app_id = ""
            new_studio_url = ""
            preview_iframe_src = ""
            cloud_origin = ""
            detected_email = ""
            last_action_ts = 0.0
            signin_seen_since = 0.0
            home_redirect_since = 0.0
            login_seq = 0
            login_done_seq = 0
            in_login_wait = False
            last_progress_ts = time.time()
            last_progress_sig = ""

            deadline = time.time() + 220.0
            while time.time() < deadline:
                time.sleep(0.55)
                if self._is_provision_stopped(acc_id, job_id):
                    return
                with self._provision_lock:
                    cur_j = self._provision_jobs.get(acc_id)
                    if cur_j is not None:
                        cur_sig = f"{cur_j.get('status')}:{cur_j.get('step_index')}:{cur_j.get('progress')}"
                        if cur_sig != last_progress_sig:
                            last_progress_sig = cur_sig
                            last_progress_ts = time.time()
                            cur_j["stalled"] = False
                        elif not in_login_wait and not cur_j.get("stalled") and (time.time() - last_progress_ts) >= 55.0:
                            cur_j["stalled"] = True
                            cur_j["updated_at"] = time.time()

                info = self._eval_split_entry_js(entry, self._JS_PROVISION_INSPECT, timeout=4.0)
                if not isinstance(info, dict):
                    cur_entry_u = str(entry.get("url") or "").lower()
                    if any(k in cur_entry_u for k in ("accounts.google.", "consent.google.", "myaccount.google.")):
                        if not in_login_wait:
                            in_login_wait = True
                            login_seq += 1
                            deadline = max(deadline, time.time() + 240.0)
                        self._update_provision_job(
                            acc_id, job_id,
                            status="needs_login", step_index=1, progress=20,
                            needs_login=True, login_url=str(entry.get("url") or ""),
                            login_seq=login_seq,
                            message="נדרשת התחברות לחשבון גוגל בחלון הדפדפן שנפתח...",
                            detail="השלם את ההתחברות לגוגל והתהליך ימשיך אוטומטית מיד בסיום.",
                        )
                    continue

                href = str(info.get("href") or "")
                host = str(info.get("host") or "").lower()
                cur_app_id = str(info.get("appId") or "")
                if info.get("userEmail") and not detected_email:
                    detected_email = str(info.get("userEmail")).strip()

                is_auth_host = any(h in host for h in ("accounts.google.", "consent.google.", "myaccount.google.", "gds.google."))
                if is_auth_host:
                    signin_seen_since = 0.0
                    home_redirect_since = 0.0
                    if not in_login_wait:
                        in_login_wait = True
                        login_seq += 1
                        deadline = max(deadline, time.time() + 240.0)
                    self._update_provision_job(
                        acc_id, job_id,
                        status="needs_login", step_index=1, progress=20,
                        needs_login=True, login_url=href or str(entry.get("url") or ""),
                        login_seq=login_seq, detected_email=detected_email,
                        message="נדרשת התחברות לחשבון גוגל בחלון הדפדפן שנפתח...",
                        detail="התחבר לחשבון גוגל הרצוי — ההקמה תמשיך אוטומטית מיד לאחר מכן.",
                    )
                    continue

                if "aistudio.google.com" in host and info.get("hasSignInBtn") and not info.get("hasAccountAvatar") and not info.get("dialogs"):
                    if signin_seen_since == 0.0:
                        signin_seen_since = time.time()
                    elif (time.time() - signin_seen_since) >= 1.8:
                        login_u = "https://accounts.google.com/ServiceLogin?continue=" + urllib.parse.quote(template_url, safe="")
                        self._navigate_split_entry(acc_id, login_u)
                        if not in_login_wait:
                            in_login_wait = True
                            login_seq += 1
                            deadline = max(deadline, time.time() + 240.0)
                        self._update_provision_job(
                            acc_id, job_id,
                            status="needs_login", step_index=1, progress=20,
                            needs_login=True, login_url=login_u, login_seq=login_seq,
                            message="נדרשת התחברות לחשבון גוגל...",
                            detail="השלם התחברות בדפדפן שנפתח והתהליך ימשיך אוטומטית.",
                        )
                        signin_seen_since = 0.0
                    continue

                if "aistudio.google.com" not in host:
                    continue

                signin_seen_since = 0.0
                if in_login_wait:
                    in_login_wait = False
                    login_done_seq += 1
                    self._update_provision_job(
                        acc_id, job_id,
                        needs_login=False, login_done_seq=login_done_seq,
                        status="opening_template", step_index=2, progress=32,
                        detected_email=detected_email,
                        message="התחברות לגוגל אומתה — טוען את תבנית המקור...", detail="",
                    )
                    if cur_app_id != template_app_id and not submitted_remix:
                        self._navigate_split_entry(acc_id, template_url)
                        time.sleep(0.8)
                        continue

                if cur_app_id == template_app_id:
                    saw_template = True
                    home_redirect_since = 0.0

                if not new_studio_url and submitted_remix and cur_app_id and cur_app_id != template_app_id and cur_app_id != old_app_id:
                    new_app_id = cur_app_id
                    new_studio_url = f"https://aistudio.google.com/apps/{new_app_id}?showAssistant=true&showPreview=true"
                    self._update_provision_job(
                        acc_id, job_id,
                        status="waiting_preview", step_index=4, progress=76,
                        studio_url=new_studio_url, detected_email=detected_email,
                        message="הפרויקט החדש נוצר — ממתין לעליית שרת התצוגה המקדימה...",
                        detail=new_studio_url,
                    )

                if new_studio_url:
                    p_src = str(info.get("previewIframeSrc") or "").strip()
                    if p_src and ".run.app" in p_src.lower():
                        preview_iframe_src = p_src
                        cloud_origin = normalize_server_url(p_src)
                        if cloud_origin:
                            break
                    now = time.time()
                    if (now - last_action_ts) >= 1.8:
                        dialogs = info.get("dialogs") or []
                        if dialogs:
                            res_act = self._eval_split_entry_js(entry, self._js_provision_act("click_accept_terms_dialog"))
                            if isinstance(res_act, dict) and res_act.get("ok"):
                                last_action_ts = now
                                continue
                        if info.get("hasPreviewBtn") and not info.get("previewBtnActive"):
                            res_pv = self._eval_split_entry_js(entry, self._js_provision_act("click_preview_mode"))
                            if isinstance(res_pv, dict) and res_pv.get("ok"):
                                last_action_ts = now
                                continue
                        if info.get("hasLaunchBtn"):
                            res_ln = self._cdp_simulate_human_activity(entry, "ms-suggestion-cards button.launch-button, button.launch-button")
                            if isinstance(res_ln, dict) and res_ln.get("ok"):
                                self._log_ui(f"auto_provision woke preview activity ({acc_id}): {res_ln}")
                                self._update_provision_job(
                                    acc_id, job_id,
                                    message="מפעיל את שרת התצוגה המקדימה...",
                                    detail=new_studio_url,
                                )
                                last_action_ts = now + 1.5
                                continue
                    continue

                if not cur_app_id and not submitted_remix and not info.get("dialogs"):
                    if home_redirect_since == 0.0:
                        home_redirect_since = time.time()
                    elif (time.time() - home_redirect_since) >= 3.0:
                        self._navigate_split_entry(acc_id, template_url)
                        home_redirect_since = 0.0
                    continue
                home_redirect_since = 0.0

                now = time.time()
                if (now - last_action_ts) < 1.5:
                    continue

                dialogs = info.get("dialogs") or []
                handled_dialog = False
                for dlg in dialogs:
                    d_text = str(dlg.get("text") or "").lower()
                    btns = dlg.get("buttons") or []
                    has_continue_app = any(
                        re.search(r"continue to the app|המשך לאפליקציה", f"{b.get('text','')} {b.get('ariaLabel','')}", re.I)
                        and not b.get("disabled")
                        for b in btns
                    )
                    has_remix_submit = any(
                        re.search(r"^(remix app|צור רמיקס|שכפל אפליקציה)$", str(b.get("text") or ""), re.I)
                        and not b.get("disabled")
                        for b in btns
                    )
                    if ("another developer" in d_text or "developed by another" in d_text or "ממפתח אחר" in d_text or has_continue_app):
                        res_act = self._eval_split_entry_js(entry, self._js_provision_act("click_continue_app"))
                        if isinstance(res_act, dict) and res_act.get("ok"):
                            self._update_provision_job(
                                acc_id, job_id,
                                status="opening_template", step_index=2, progress=40,
                                message="מאשר פתיחת אפליקציית התבנית...",
                            )
                            last_action_ts = now
                            handled_dialog = True
                            break
                    if has_remix_submit or ("remix" in d_text and any(re.search(r"remix app", str(b.get("text") or ""), re.I) for b in btns)):
                        res_act = self._eval_split_entry_js(entry, self._js_provision_act("click_remix_submit"))
                        if isinstance(res_act, dict) and res_act.get("ok"):
                            submitted_remix = True
                            self._update_provision_job(
                                acc_id, job_id,
                                status="creating_project", step_index=3, progress=64,
                                message="מייצר פרויקט חדש (Remix app)...",
                            )
                            last_action_ts = now + 1.0
                            handled_dialog = True
                            break

                if handled_dialog:
                    continue

                if info.get("hasInlineContinueApp"):
                    res_act = self._eval_split_entry_js(entry, self._js_provision_act("click_continue_app"))
                    if isinstance(res_act, dict) and res_act.get("ok"):
                        self._update_provision_job(
                            acc_id, job_id,
                            status="opening_template", step_index=2, progress=40,
                            message="מאשר פתיחת אפליקציית התבנית...",
                        )
                        last_action_ts = now
                        continue

                if dialogs:
                    res_terms = self._eval_split_entry_js(entry, self._js_provision_act("click_accept_terms_dialog"))
                    if isinstance(res_terms, dict) and res_terms.get("ok"):
                        last_action_ts = now
                        continue

                if (cur_app_id == template_app_id or saw_template) and info.get("hasRemixBtn") and info.get("readyState") == "complete":
                    res_rmx = self._eval_split_entry_js(entry, self._js_provision_act("click_open_remix"))
                    if isinstance(res_rmx, dict) and res_rmx.get("ok"):
                        self._update_provision_job(
                            acc_id, job_id,
                            status="clicking_remix", step_index=3, progress=52,
                            message="פותח חלון שכפול פרויקט (Remix)...",
                        )
                        last_action_ts = now
                        continue

            if self._is_provision_stopped(acc_id, job_id):
                return

            if not new_studio_url or not cloud_origin:
                self._update_provision_job(
                    acc_id, job_id,
                    active=False, status="failed",
                    error="לא הצלחנו להשלים את יצירת ה-Remix או לחלץ את כתובת שרת הענן בזמן שהוקצב.",
                    message="תם הזמן להמתנה ליצירת הפרויקט ושרת הענן",
                    finished_at=time.time(),
                )
                return

            patch_acc: dict[str, Any] = {
                "studio_url": new_studio_url,
                "cloud_server_url": cloud_origin,
            }
            if detected_email and not str(acc.get("email") or "").strip():
                patch_acc["email"] = detected_email
            self._runtime.accounts.update_account(acc_id, patch_acc)

            self._update_provision_job(
                acc_id, job_id,
                status="waiting_preview", step_index=4, progress=85,
                studio_url=new_studio_url, cloud_server_url=cloud_origin,
                detected_email=detected_email,
                message="שרת הענן זוהה — ממתין לעליית השרת...",
                detail=cloud_origin,
            )

            cookie_header = self._read_split_cookies_header(acc_id, cloud_origin, extra_url=preview_iframe_src)
            probe = probe_server_health(cloud_origin, cookie_header)
            boot_started = time.time()
            boot_deadline = boot_started + 90.0
            while not probe.get("reachable") and time.time() < boot_deadline:
                if self._is_provision_stopped(acc_id, job_id):
                    return
                if (time.time() - boot_started) >= 60.0:
                    self._update_provision_job(acc_id, job_id, stalled=True)
                time.sleep(1.2)
                probe = probe_server_health(cloud_origin, cookie_header)

            if not probe.get("reachable"):
                self._update_provision_job(
                    acc_id, job_id,
                    active=False, status="failed",
                    studio_url=new_studio_url, cloud_server_url=cloud_origin,
                    error=str(probe.get("error") or "שרת התצוגה המקדימה לא הגיב בזמן"),
                    message="הפרויקט נשמר אך שרת הענן עדיין אינו זמין",
                    finished_at=time.time(),
                )
                return

            self._update_provision_job(
                acc_id, job_id,
                status="authenticating_cloud", step_index=5, progress=92,
                message="מאמת הרשאות ענן ומחבר את ה-WebSocket...",
                detail=cloud_origin,
            )

            if not probe.get("auth_ok"):
                auth_nav_target = preview_iframe_src if preview_iframe_src.startswith(cloud_origin) else f"{cloud_origin}/api/health"
                self._navigate_split_entry(acc_id, auth_nav_target)
                auth_deadline = time.time() + 180.0
                auth_nav_started = time.time()
                last_sig = ""
                while time.time() < auth_deadline:
                    if self._is_provision_stopped(acc_id, job_id):
                        return
                    time.sleep(0.45)
                    cur_u = str(entry.get("url") or "")
                    low_u = cur_u.lower()
                    if any(k in low_u for k in ("accounts.google.", "consent.google.", "myaccount.google.")):
                        if (time.time() - auth_nav_started) >= 4.0 and not in_login_wait:
                            in_login_wait = True
                            login_seq += 1
                            self._update_provision_job(
                                acc_id, job_id,
                                status="needs_login", step_index=5, progress=92,
                                needs_login=True, login_url=cur_u, login_seq=login_seq,
                                message="נדרש אישור חשבון גוגל לחיבור הענן בדפדפן שנפתח...",
                            )
                        continue
                    if not low_u.startswith(cloud_origin.lower()):
                        continue
                    if "__cookie_check" in low_u or "auth-bridge" in low_u:
                        continue
                    cookie_header = self._read_split_cookies_header(acc_id, cloud_origin, extra_url=cur_u)
                    sig = cookie_header or "__empty__"
                    if sig == last_sig:
                        continue
                    last_sig = sig
                    probe = probe_server_health(cloud_origin, cookie_header)
                    if probe.get("auth_ok"):
                        if in_login_wait:
                            in_login_wait = False
                            login_done_seq += 1
                            self._update_provision_job(acc_id, job_id, needs_login=False, login_done_seq=login_done_seq)
                        break

            self._navigate_split_entry(acc_id, new_studio_url)

            with self._chat_lock:
                chat_ent = self._chat_views.get(acc_id)
            if chat_ent is not None:
                try:
                    self.chat_view_action("set_url", new_studio_url, acc_id)
                except Exception:
                    pass

            connected_ok = False
            if probe.get("auth_ok"):
                self._apply_cloud_cookies(cloud_origin, cookie_header, pin=acc_pin, account_id=acc_id)
                if auto_connect:
                    if acc_id != self._runtime.accounts.active_account_id:
                        self._runtime.accounts.switch_account(acc_id, ensure_window=False)
                    self._runtime.cloud.connect(cloud_origin, acc_pin, wait_sec=5.0)
                    wait_ws = time.time() + 6.0
                    while time.time() < wait_ws:
                        st_cld = self._runtime.cloud.get_status()
                        if st_cld.get("connected"):
                            connected_ok = True
                            break
                        time.sleep(0.3)
            elif auto_connect:
                if acc_id != self._runtime.accounts.active_account_id:
                    self._runtime.accounts.switch_account(acc_id, ensure_window=False)
                self._runtime.cloud.connect(cloud_origin, acc_pin, wait_sec=3.0)
                connected_ok = bool(self._runtime.cloud.get_status().get("connected"))

            final_msg = "הפרויקט החדש הוקם, נשמר וחובר לענן בהצלחה!" if connected_ok else "הפרויקט החדש הוקם ונשמר בהצלחה!"
            self._update_provision_job(
                acc_id, job_id,
                active=False, status="completed", step_index=5, progress=100,
                needs_login=False,
                studio_url=new_studio_url, cloud_server_url=cloud_origin,
                cloud_connected=connected_ok, detected_email=detected_email,
                message=final_msg,
                detail=f"{cloud_origin}" + (" • WebSocket מחובר" if connected_ok else ""),
                finished_at=time.time(),
            )
            self._log_ui(f"הקמת פרויקט אוטומטית הושלמה עבור {acc_id}: {new_studio_url} -> {cloud_origin}")
        except Exception as exc:
            self._log_ui(f"auto_provision error ({acc_id}): {exc}")
            self._update_provision_job(
                acc_id, job_id,
                active=False, status="failed", needs_login=False,
                error=str(exc), message=f"שגיאה בהקמת הפרויקט: {exc}",
                finished_at=time.time(),
            )
        finally:
            with self._provision_lock:
                cur_j = self._provision_jobs.get(acc_id)
                if cur_j and cur_j.get("job_id") == job_id and cur_j.get("active"):
                    cur_j["active"] = False
                    cur_j["needs_login"] = False
            self._sync_split_bounds()

    @staticmethod
    def _extract_app_id(url: str) -> str:
        m = re.search(r"/apps/((?:drive/)?[^/?#]+)", str(url or ""))
        return m.group(1).strip() if m else ""

    @classmethod
    def _build_chat_studio_url(cls, raw_url: str) -> str:
        clean = str(raw_url or "").strip() or "https://aistudio.google.com/"
        if "://" not in clean and not clean.startswith("about:"):
            clean = "https://" + clean
        try:
            parts = urllib.parse.urlsplit(clean)
            if "aistudio.google.com" in (parts.netloc or "").lower() and "/apps/" in (parts.path or ""):
                q = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
                q.pop("showPreview", None)
                q["showAssistant"] = ["true"]
                new_query = urllib.parse.urlencode(q, doseq=True)
                return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
        except Exception:
            pass
        return clean

    def _resolve_chat_studio_url(self, account_id: str = "", override_url: str = "") -> str:
        cand = str(override_url or "").strip()
        if not cand and self._runtime is not None:
            acc = self._runtime.accounts.resolve_account(account_id or None)
            if acc:
                cand = str(acc.get("studio_url") or "").strip()
            if not cand:
                cand = str(getattr(self._runtime.cfg, "studio_url", "") or "").strip()
        return self._build_chat_studio_url(cand or "https://aistudio.google.com/")

    @classmethod
    def _is_allowed_chat_url(cls, target_url: str, allowed_studio_url: str) -> bool:
        raw = str(target_url or "").strip()
        if not raw or raw == "about:blank":
            return True
        low = raw.lower()
        if low.startswith("javascript:") or low.startswith("data:") or low.startswith("blob:"):
            return True
        try:
            p = urllib.parse.urlsplit(raw)
        except Exception:
            return False
        host = (p.hostname or "").lower()
        if p.scheme not in ("http", "https"):
            return False
        if (
            host == "accounts.google.com"
            or host.startswith("accounts.google.")
            or host in ("accounts.youtube.com", "consent.google.com", "myaccount.google.com", "gds.google.com")
        ):
            return True
        if host == "aistudio.google.com":
            allowed_app_id = cls._extract_app_id(allowed_studio_url)
            target_app_id = cls._extract_app_id(raw)
            if allowed_app_id:
                return target_app_id == allowed_app_id
            return True
        return False

    @classmethod
    def _build_chat_lock_script(
        cls,
        allowed_studio_url: str,
        translate_thoughts: bool = True,
        dark_theme: bool = False,
        voice_config: dict[str, Any] | None = None,
    ) -> str:
        app_id_json = json.dumps(cls._extract_app_id(allowed_studio_url))
        tr_init_json = json.dumps(bool(translate_thoughts))
        dark_init_json = json.dumps(bool(dark_theme))
        vc = voice_config if isinstance(voice_config, dict) else {}
        voice_init_json = json.dumps({
            "enabled": bool(vc.get("enabled", True)),
            "key": str(vc.get("key") or "ctrl_double"),
            "delay_ms": max(500, min(4000, int(vc.get("delay_ms") or 1500))),
        })
        script = r"""
(() => {
  window.__GC_ALLOWED_APP_ID__ = window.__GC_ALLOWED_APP_ID__ || __GC_APP_ID_JSON__;
  window.__GC_TR_THOUGHTS__ = __GC_TR_INIT__;
  window.__GC_DARK_THEME__ = __GC_DARK_INIT__;
  window.__GC_VOICE_CFG__ = __GC_VOICE_INIT__;

  const applyChatDarkTheme = (isDark) => {
    window.__GC_DARK_THEME__ = Boolean(isDark);
    try {
      const root = document.documentElement;
      if (root) {
        root.classList.toggle("gc-dark", window.__GC_DARK_THEME__);
        root.style.colorScheme = window.__GC_DARK_THEME__ ? "dark" : "light";
      }
      if (document.body) {
        document.body.classList.toggle("dark-theme", window.__GC_DARK_THEME__);
        document.body.classList.toggle("light-theme", !window.__GC_DARK_THEME__);
      }
    } catch (_) {}
  };
  window.__gcSetChatTheme = applyChatDarkTheme;

  try {
    if (!window.__GC_VIS_PATCHED__) {
      window.__GC_VIS_PATCHED__ = true;
      try { Object.defineProperty(document, "hidden", { configurable: true, get: () => false }); } catch (_) {}
      try { Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" }); } catch (_) {}
      try { Object.defineProperty(document, "webkitHidden", { configurable: true, get: () => false }); } catch (_) {}
      try { Object.defineProperty(document, "webkitVisibilityState", { configurable: true, get: () => "visible" }); } catch (_) {}
      document.addEventListener("visibilitychange", (ev) => {
        if (window.__GC_VOICE_REC_ACTIVE__) {
          try { ev.stopImmediatePropagation(); } catch (_) {}
        }
      }, true);
    }
  } catch (_) {}

  window.__gcSetVoiceHotkeyConfig = (cfg) => {
    if (!cfg || typeof cfg !== "object") return;
    window.__GC_VOICE_CFG__ = {
      enabled: cfg.enabled !== false,
      key: String(cfg.key || "ctrl_double"),
      delay_ms: Math.max(500, Math.min(4000, Number(cfg.delay_ms) || 1500)),
    };
  };

  const _matchesVoiceKey = (e, spec) => {
    const k = String(e.key || "");
    const code = String(e.code || "");
    if (spec === "ctrl_double") return k === "Control" && !e.shiftKey && !e.altKey && !e.metaKey;
    if (spec === "shift_double") return k === "Shift" && !e.ctrlKey && !e.altKey && !e.metaKey;
    if (spec === "alt_double") return k === "Alt" && !e.ctrlKey && !e.shiftKey && !e.metaKey;
    if (spec === "enter_double") return (k === "Enter" || code === "Enter" || code === "NumpadEnter") && !e.ctrlKey && !e.shiftKey && !e.altKey && !e.metaKey;
    if (spec === "capslock_double") return (k === "CapsLock" || code === "CapsLock") && !e.ctrlKey && !e.altKey && !e.metaKey;
    if (spec === "f8_double") return (k === "F8" || code === "F8") && !e.ctrlKey && !e.altKey && !e.metaKey;
    if (spec === "f9_double") return (k === "F9" || code === "F9") && !e.ctrlKey && !e.altKey && !e.metaKey;
    if (spec === "pause_double") return (k === "Pause" || code === "Pause") && !e.ctrlKey && !e.altKey && !e.metaKey;
    if (spec.startsWith("code:")) {
      const target = spec.slice(5);
      if (target === "Enter" || target === "NumpadEnter") {
        return (k === "Enter" || code === "Enter" || code === "NumpadEnter") && !e.ctrlKey && !e.shiftKey && !e.altKey && !e.metaKey;
      }
      return (code === target || k.toLowerCase() === target.toLowerCase()) && !e.ctrlKey && !e.altKey && !e.metaKey;
    }
    return false;
  };

  window.__gcTriggerVoiceDictation = (delayOverrideMs) => {
    if (window.__GC_VOICE_BUSY__) return false;
    window.__GC_VOICE_BUSY__ = true;
    try {
      const cfg = window.__GC_VOICE_CFG__ || {};
      const delayMs = Math.max(500, Math.min(4000, Number(delayOverrideMs || cfg.delay_ms) || 1500));
      const postStatus = (st, extra) => {
        try {
          if (window.chrome && window.chrome.webview && window.chrome.webview.postMessage) {
            window.chrome.webview.postMessage(JSON.stringify({ type: "gc_voice_status", state: st, delay_ms: delayMs, ...(extra || {}) }));
          }
        } catch (_) {}
      };
      const isVisibleBtn = (b) => {
        if (!b || !b.getBoundingClientRect) return false;
        const cs = getComputedStyle(b);
        if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
        const r = b.getBoundingClientRect();
        if (r.width >= 12 && r.height >= 12) return true;
        return (document.documentElement && document.documentElement.clientWidth < 50);
      };
      const btnMetaText = (b) => {
        if (!b) return "";
        return (
          (b.getAttribute("aria-label") || "") + " " +
          (b.getAttribute("mattooltip") || "") + " " +
          (b.getAttribute("ng-reflect-message") || "") + " " +
          (b.getAttribute("data-tooltip") || "") + " " +
          (b.getAttribute("title") || "") + " " +
          (b.getAttribute("data-test-id") || "") + " " +
          (b.getAttribute("data-testid") || "") + " " +
          (b.innerText || b.textContent || "")
        ).toLowerCase();
      };
      const qAll = (sc, sel) => {
        if (!sc || !sc.querySelectorAll) return [];
        try { return Array.from(sc.querySelectorAll(sel)); } catch (_) { return []; }
      };
      const getComposer = () => {
        const tas = qAll(document, "ms-code-assistant-composer textarea, ms-code-assistant-chat textarea, textarea");
        const ta = tas.find((t) => { const r = t.getBoundingClientRect(); return r.width > 20 && r.height > 10; }) || tas[0] || null;
        const ces = !ta ? qAll(document, "[contenteditable='true'][role='textbox'], ms-code-assistant-composer [contenteditable='true']") : [];
        const ce = !ta ? (ces.find((c) => { const r = c.getBoundingClientRect(); return r.width > 20 && r.height > 10; }) || ces[0] || null) : null;
        const el = ta || ce;
        let root = (el && el.closest("ms-code-assistant-composer, ms-prompt-composer, ms-composer, form")) || null;
        if (!root && el) {
          let cur = el.parentElement;
          let fallback = null;
          for (let i = 0; i < 8 && cur && cur !== document.body; i++) {
            const r = cur.getBoundingClientRect();
            const btns = cur.querySelectorAll("button, [role='button']");
            if (r.height > 40 && r.height < 420 && btns.length >= 2) {
              root = cur;
              if (Array.from(btns).slice(0, 20).some((b) => /mic|voice|dictat|record|send|arrow_upward|default/.test(btnMetaText(b)))) break;
            } else if (!fallback && r.height > 40 && r.height < 420 && btns.length >= 1) {
              fallback = cur;
            }
            if (r.height >= 420) break;
            cur = cur.parentElement;
          }
          if (!root) root = fallback || (el.closest(".input-container, .bottom-container") || el.parentElement);
        }
        if (!root) {
          const stt = document.querySelector("ms-stt-button, button[aria-label='Voice input' i], button[aria-label*='voice' i], button[aria-label*='mic' i]");
          root = (stt && stt.closest("ms-code-assistant-composer, .input-container, .bottom-container")) || null;
        }
        return { el, ta, ce, root };
      };
      const MIC_FAST_SEL = "ms-stt-button button, button[aria-label='Voice input' i], button[aria-label*='voice' i], button[aria-label*='mic' i], button[aria-label*='dictat' i], button[aria-label*='speech' i], button[aria-label*='record' i], button[aria-label*='הקלט'], button[aria-label*='מיקרופון'], [role='button'][aria-label*='voice' i], [role='button'][aria-label*='mic' i]";
      const findMicBtn = (root, el) => {
        const scopes = [];
        if (root) scopes.push(root);
        const outer = el && el.closest ? el.closest("ms-code-assistant-composer, ms-code-assistant-chat, form") : null;
        if (outer && !scopes.includes(outer)) scopes.push(outer);
        scopes.push(document);
        for (const sc of scopes) {
          const fast = qAll(sc, MIC_FAST_SEL).filter((b) => isVisibleBtn(b) && !b.closest("header, nav, [role='navigation'], .history-list"));
          if (fast.length) {
            const sttPref = fast.find((b) => b.closest("ms-stt-button") || (b.getAttribute("aria-label") || "").toLowerCase() === "voice input");
            if (sttPref) return sttPref;
            return fast[0];
          }
          if (sc !== document) {
            const localBtns = qAll(sc, "button, [role='button']").slice(0, 40).filter(isVisibleBtn);
            const match = localBtns.find((b) => !b.closest("header, nav, .history-list") && /mic|voice|dictat|record|הקלט|מיקרופון|speech/.test(btnMetaText(b)));
            if (match) return match;
          }
        }
        return null;
      };
      const isMicDomActive = (micBtn) => {
        if (!micBtn) return false;
        const sttHost = micBtn.closest("ms-stt-button");
        const cls = (String(micBtn.className || "") + " " + String(sttHost ? sttHost.className : "")).toLowerCase();
        const pressed = (micBtn.getAttribute("aria-pressed") || "").toLowerCase() === "true" || (micBtn.getAttribute("aria-selected") || "").toLowerCase() === "true" || (micBtn.getAttribute("data-active") || "").toLowerCase() === "true";
        const al = btnMetaText(micBtn);
        const txt = (micBtn.innerText || "").toLowerCase();
        return pressed || /active|recording|listening|puls/.test(cls) || /stop|listening|recording|עצור|הפסק/.test(al) || txt.includes("mic_off") || txt.includes("graphic_eq") || txt.includes("stop");
      };
      const SEND_FAST_SEL = "button.send-button:not(.running), ms-run-button button:not(.running), [data-test-id='send-message-button']";
      const findSendBtn = (root, el, micBtn) => {
        const scopes = [];
        if (root) scopes.push(root);
        if (micBtn && micBtn.parentElement && !scopes.includes(micBtn.parentElement)) scopes.push(micBtn.parentElement);
        const outer = el && el.closest ? el.closest("ms-code-assistant-composer, ms-code-assistant-chat, form") : null;
        if (outer && !scopes.includes(outer)) scopes.push(outer);
        scopes.push(document);
        for (const sc of scopes) {
          const exact = qAll(sc, SEND_FAST_SEL).find((b) => isVisibleBtn(b) && !b.disabled && b.getAttribute("aria-disabled") !== "true");
          if (exact) return exact;
          if (sc !== document) {
            const btns = qAll(sc, "button, [role='button']").slice(0, 40).filter((b) => {
              if (b === micBtn) return false;
              if (b.closest("header, nav, ms-add-media-menu, ms-mode-selector, ms-stt-button, [class*='bug'], [class*='feedback']")) return false;
              if (!isVisibleBtn(b) || b.disabled || b.getAttribute("aria-disabled") === "true" || b.classList.contains("running")) return false;
              const meta = btnMetaText(b);
              if (/stop|cancel|bug|feedback|mic|voice|dictat|attach|add|default/.test(meta)) return false;
              return true;
            });
            const explicit = btns.find((b) => /arrow_upward|send|run|שלח|submit/.test(btnMetaText(b)) || b.getAttribute("type") === "submit");
            if (explicit) return explicit;
            if (micBtn) {
              const mr = micBtn.getBoundingClientRect();
              const sib = btns.find((b) => {
                const r = b.getBoundingClientRect();
                return Math.abs(r.top - mr.top) < 28 && r.left >= mr.right - 6 && r.left <= mr.right + 72;
              });
              if (sib) return sib;
            }
          }
        }
        return null;
      };

      const comp = getComposer();
      const micBtn = findMicBtn(comp.root, comp.el);
      if (!micBtn) {
        postStatus("no_mic");
        return false;
      }
      const currentlyActive = isMicDomActive(micBtn) || Boolean(window.__GC_VOICE_REC_ACTIVE__);
      if (window.__GC_VOICE_SEND_TIMER__) {
        clearTimeout(window.__GC_VOICE_SEND_TIMER__);
        window.__GC_VOICE_SEND_TIMER__ = null;
      }
      if (!currentlyActive) {
        window.__GC_VOICE_REC_ACTIVE__ = true;
        micBtn.click();
        postStatus("started");
        return true;
      }
      window.__GC_VOICE_REC_ACTIVE__ = false;
      micBtn.click();
      postStatus("stopping");
      window.__GC_VOICE_SEND_TIMER__ = setTimeout(() => {
        window.__GC_VOICE_SEND_TIMER__ = null;
        const latest = getComposer();
        const readComposerText = () => {
          const inp = latest.ta || latest.ce || latest.el;
          if (!inp) return "";
          const v = (inp.tagName === "TEXTAREA" || inp.tagName === "INPUT") ? inp.value : (inp.innerText || inp.textContent || "");
          return String(v || "").replace(/\u200b/g, "").trim();
        };
        let tries = 0;
        const trySend = () => {
          tries += 1;
          const txt = readComposerText();
          const btn = findSendBtn(latest.root, latest.el, findMicBtn(latest.root, latest.el));
          if (btn && txt) {
            btn.click();
            postStatus("sent");
            return;
          }
          if (tries < 10) {
            setTimeout(trySend, 130);
            return;
          }
          if (!txt) {
            postStatus("empty");
            return;
          }
          if (btn) {
            btn.click();
            postStatus("sent");
          } else if (latest.el) {
            latest.el.focus();
            latest.el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
            latest.el.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
            postStatus("sent");
          }
        };
        trySend();
      }, delayMs);
      return true;
    } catch (_) {
      return false;
    } finally {
      window.__GC_VOICE_BUSY__ = false;
    }
  };

  if (!window.__GC_LOCKS_INSTALLED__) {
    window.__GC_LOCKS_INSTALLED__ = true;
    let _vCand = null;
    let _vLastTapUp = 0;
    let _vLastFire = 0;
    const _vReset = () => { _vCand = null; _vLastTapUp = 0; };
    window.addEventListener("blur", _vReset, true);
    document.addEventListener("visibilitychange", () => { if (document.hidden) _vReset(); }, true);
    document.addEventListener("click", (ev) => {
      try {
        if (!ev.isTrusted) return;
        const t = ev.target;
        const clickedMic = t && t.closest ? t.closest("ms-stt-button button, button[aria-label*='voice' i], button[aria-label*='mic' i], button[aria-label*='dictat' i], [role='button'][aria-label*='voice' i]") : null;
        if (clickedMic) {
          setTimeout(() => {
            const al = ((clickedMic.getAttribute("aria-label") || "") + " " + (clickedMic.innerText || "")).toLowerCase();
            const pressed = (clickedMic.getAttribute("aria-pressed") || "").toLowerCase() === "true";
            window.__GC_VOICE_REC_ACTIVE__ = pressed || /active|recording|listening|puls/.test(String(clickedMic.className || "").toLowerCase()) || /stop|mic_off|graphic_eq/.test(al);
          }, 120);
        } else if (t && t.closest && t.closest("button.send-button, ms-run-button button, [data-test-id='send-message-button']")) {
          window.__GC_VOICE_REC_ACTIVE__ = false;
          if (window.__GC_VOICE_SEND_TIMER__) { clearTimeout(window.__GC_VOICE_SEND_TIMER__); window.__GC_VOICE_SEND_TIMER__ = null; }
        }
      } catch (_) {}
    }, true);
    window.addEventListener("keydown", (ev) => {
      try {
        if (!ev.isTrusted) return;
        const cfg = window.__GC_VOICE_CFG__ || {};
        if (!cfg.enabled) { _vReset(); return; }
        if (ev.repeat || ev.isComposing) return;
        const spec = String(cfg.key || "ctrl_double");
        const now = Date.now();
        if (_matchesVoiceKey(ev, spec)) {
          if ((spec === "enter_double" || spec === "code:Enter" || spec === "code:NumpadEnter") && window.__GC_VOICE_REC_ACTIVE__) {
            ev.preventDefault();
            ev.stopPropagation();
          }
          _vCand = { downAt: now, tainted: false };
        } else {
          if (_vCand) _vCand.tainted = true;
          _vLastTapUp = 0;
        }
      } catch (_) {}
    }, true);
    window.addEventListener("keyup", (ev) => {
      try {
        if (!ev.isTrusted) return;
        const cfg = window.__GC_VOICE_CFG__ || {};
        if (!cfg.enabled) { _vReset(); return; }
        if (!_vCand) return;
        const spec = String(cfg.key || "ctrl_double");
        const now = Date.now();
        const keyMatch = (spec === "ctrl_double" && ev.key === "Control")
          || (spec === "shift_double" && ev.key === "Shift")
          || (spec === "alt_double" && ev.key === "Alt")
          || (spec === "enter_double" && (ev.key === "Enter" || ev.code === "Enter" || ev.code === "NumpadEnter"))
          || _matchesVoiceKey(ev, spec);
        if (!keyMatch) return;
        if ((spec === "enter_double" || spec === "code:Enter" || spec === "code:NumpadEnter") && window.__GC_VOICE_REC_ACTIVE__) {
          ev.preventDefault();
          ev.stopPropagation();
        }
        if (!_vCand.tainted && (now - _vCand.downAt) <= 420) {
          if (_vLastTapUp && (now - _vLastTapUp) >= 40 && (now - _vLastTapUp) <= 480 && (now - _vLastFire) >= 650) {
            _vLastTapUp = 0;
            _vLastFire = now;
            _vCand = null;
            if (window.chrome && window.chrome.webview && window.chrome.webview.postMessage) {
              window.chrome.webview.postMessage(JSON.stringify({ type: "gc_voice_hotkey" }));
            }
          } else {
            _vLastTapUp = now;
            _vCand = null;
          }
        } else {
          _vReset();
        }
      } catch (_) {}
    }, true);
    // 1. Block popups (keep right-click copy/paste context menu enabled)
    try { window.open = function () { return null; }; } catch (_) {}

    // 2. Block mouse side Back/Forward buttons & Back/Forward/Nav keyboard shortcuts
    for (const evName of ["mousedown", "mouseup", "auxclick", "pointerdown", "pointerup"]) {
      window.addEventListener(evName, (e) => {
        if (e.button === 3 || e.button === 4) {
          e.preventDefault();
          e.stopPropagation();
          e.stopImmediatePropagation();
        }
      }, true);
    }
    window.addEventListener("keydown", (e) => {
      const k = String(e.key || "");
      if (k === "BrowserBack" || k === "BrowserForward" || k === "BrowserRefresh") {
        e.preventDefault(); e.stopPropagation(); return;
      }
      if (e.altKey && (k === "ArrowLeft" || k === "ArrowRight")) {
        e.preventDefault(); e.stopPropagation(); return;
      }
      if (k === "F5" || ((e.ctrlKey || e.metaKey) && ["l", "n", "t", "w", "r", "p"].includes(k.toLowerCase()))) {
        e.preventDefault(); e.stopPropagation(); return;
      }
      if (k === "Backspace") {
        const ae = document.activeElement;
        const isEd = ae && (ae.tagName === "TEXTAREA" || ae.tagName === "INPUT" || ae.isContentEditable);
        if (!isEd) { e.preventDefault(); e.stopPropagation(); }
      }
    }, true);
  }

  const sendChatLoadedSignal = () => {
    try {
      if (String(location.protocol || "").startsWith("chrome-error")) return false;
      const curHref = String(location.href || "");
      if (!curHref || curHref === "about:blank") return false;
      if (window.__GC_READY_SENT_URL__ === curHref) return true;
      const hasInteractive = Boolean(
        document.querySelector(
          "ms-code-assistant-chat textarea, ms-code-assistant-composer textarea, textarea, [contenteditable=\x27true\x27], input[type=\x27email\x27], input[type=\x27password\x27]"
        )
      );
      const bodyLen = (document.body && document.body.innerText) ? document.body.innerText.trim().length : 0;
      const btnCount = document.querySelectorAll("button, a[role=\x27button\x27]").length;
      if (hasInteractive || (btnCount >= 2 && bodyLen > 20)) {
        window.__GC_READY_SENT_URL__ = curHref;
        try {
          if (window.chrome && window.chrome.webview && window.chrome.webview.postMessage) {
            window.chrome.webview.postMessage(JSON.stringify({ type: "gc_chat_loaded", url: curHref }));
          }
        } catch (_) {}
        return true;
      }
    } catch (_) {}
    return false;
  };

  const host = String(location.hostname || "").toLowerCase();
  if (host !== "aistudio.google.com") {
    try {
      if (!sendChatLoadedSignal()) {
        document.addEventListener("DOMContentLoaded", () => { sendChatLoadedSignal(); }, true);
        window.addEventListener("load", () => { sendChatLoadedSignal(); }, true);
        let _nonAiTries = 0;
        const _nonAiTimer = setInterval(() => {
          _nonAiTries++;
          if (sendChatLoadedSignal() || _nonAiTries > 30) clearInterval(_nonAiTimer);
        }, 500);
      }
    } catch (_) {}
    return;
  }

  // 3. Enforce clean Chat-only AI Studio CSS + scrollbar removal + RTL reading alignment
  const CSS_TEXT = `
    ms-console-embed .page-header,
    ms-console-subheader,
    ms-build-mode-toggle,
    ms-console-splitter,
    ms-console-embed .console-right-panel,
    ms-applet-preview-toolbar,
    ms-applet-viewport-controls,
    ms-applet-viewer,
    ms-global-banner,
    ms-sliding-drawer,
    ms-settings-sidebar,
    ms-features-sidebar,
    ms-console-editor-settings,
    ms-navbar,
    ms-left-nav,
    mat-sidenav.sidenav,
    .sidenav-container > mat-sidenav,
    [data-test-id="back-button"],
    [data-test-id="preview-mode-btn"],
    [data-test-id="code-mode-btn"],
    [data-test-id="more-modes-btn"],
    a[routerlink="/apps"],
    .skip-content,
    .gc-hide-el {
      display: none !important;
      visibility: hidden !important;
      pointer-events: none !important;
    }
    ms-code-assistant-chat > .header,
    ms-code-assistant-chat .chat-stage > .header,
    ms-code-assistant-chat > .container > .header,
    ms-code-assistant-chat > .container > .chat-stage > .header {
      position: absolute !important;
      width: 0 !important;
      height: 0 !important;
      min-width: 0 !important;
      min-height: 0 !important;
      max-height: 0 !important;
      margin: 0 !important;
      padding: 0 !important;
      border: 0 !important;
      overflow: hidden !important;
      opacity: 0 !important;
      visibility: hidden !important;
      pointer-events: none !important;
    }
    html, body, app-root, ms-app, .banner-and-app-container, .makersuite-layout,
    .layout-wrapper, .layout-main, ms-console-component, ms-console-embed,
    ms-console-embed .root, ms-console-embed .root > .container,
    ms-console-embed .console-left-panel, ms-console-embed .console-left-panel.visible,
    ms-code-assistant-chat, ms-code-assistant-chat > .container {
      width: 100% !important;
      max-width: 100% !important;
      min-width: 0 !important;
      margin: 0 !important;
    }
    ms-console-embed,
    ms-console-embed .root,
    ms-console-embed .root > .container,
    ms-console-embed .console-left-panel,
    ms-console-embed .console-left-panel.visible,
    ms-code-assistant-chat,
    ms-code-assistant-chat > .container,
    ms-code-assistant-chat .chat-stage {
      border: 0 !important;
      border-left: 0 !important;
      border-right: 0 !important;
      border-top: 0 !important;
      border-bottom: 0 !important;
      box-shadow: none !important;
      outline: none !important;
    }
    ms-console-embed .root,
    ms-console-embed .root > .container {
      height: 100% !important;
    }
    html, body {
      background: #ffffff !important;
      overflow: hidden !important;
    }
    html:not(.gc-dark) ms-console-embed,
    html:not(.gc-dark) ms-console-embed .console-left-panel {
      background: #ffffff !important;
    }
    html.gc-dark,
    html.gc-dark body,
    html.gc-dark ms-console-embed,
    html.gc-dark ms-console-embed .console-left-panel {
      background: #202124 !important;
    }
    ms-console-embed .console-left-panel,
    ms-console-embed .console-left-panel.visible {
      display: flex !important;
      flex: 1 1 100% !important;
      height: 100% !important;
      visibility: visible !important;
      opacity: 1 !important;
    }
    ms-code-assistant-chat {
      display: block !important;
      height: 100% !important;
    }

    /* Hide scrollbars visually while preserving wheel scrolling */
    html, body, ms-console-embed, ms-code-assistant-chat,
    ms-code-assistant-chat *, .cdk-virtual-scroll-viewport,
    .mat-sidenav-content {
      scrollbar-width: none !important;
      -ms-overflow-style: none !important;
    }
    ::-webkit-scrollbar,
    ::-webkit-scrollbar-track,
    ::-webkit-scrollbar-thumb,
    ::-webkit-scrollbar-button,
    ::-webkit-scrollbar-corner {
      width: 0 !important;
      height: 0 !important;
      display: none !important;
      background: transparent !important;
    }

    /* Model Settings Menu cleanup helpers */
    .ms-sliding-right-panel-dialog ms-horizontal-scroll button.chevron-btn,
    .cdk-overlay-pane ms-horizontal-scroll button.chevron-btn {
      display: none !important;
      visibility: hidden !important;
      pointer-events: none !important;
    }
    .ms-sliding-right-panel-dialog ms-horizontal-scroll .scroll-container,
    .cdk-overlay-pane ms-horizontal-scroll .scroll-container {
      mask-image: none !important;
      -webkit-mask-image: none !important;
      overflow: visible !important;
    }
    .ms-sliding-right-panel-dialog ms-horizontal-scroll .scroll-container::before,
    .ms-sliding-right-panel-dialog ms-horizontal-scroll .scroll-container::after {
      display: none !important;
    }
    .ms-sliding-right-panel-dialog ms-horizontal-scroll .content-container,
    .gc-clean-tabbar {
      overflow: visible !important;
      max-width: none !important;
      width: auto !important;
      gap: 8px !important;
      flex-wrap: nowrap !important;
    }
    .gc-clean-tabitem {
      max-width: none !important;
      width: auto !important;
      overflow: visible !important;
      text-overflow: clip !important;
      white-space: nowrap !important;
      flex-shrink: 0 !important;
    }

    /* RTL reading alignment for chat messages & translated thoughts/tasks, keeping code LTR */
    ms-code-assistant-chat ms-console-turn ms-cmark-node,
    ms-code-assistant-chat ms-console-turn p,
    ms-code-assistant-chat ms-console-turn li,
    ms-code-assistant-chat ms-console-turn blockquote,
    ms-code-assistant-chat ms-console-turn h1,
    ms-code-assistant-chat ms-console-turn h2,
    ms-code-assistant-chat ms-console-turn h3,
    ms-code-assistant-chat ms-console-turn h4,
    ms-code-assistant-chat .v4-prose-markdown,
    ms-code-assistant-chat .v4-prose-markdown p,
    ms-code-assistant-chat .v4-prose-markdown li,
    ms-code-assistant-chat .v4-prose-markdown blockquote,
    ms-code-assistant-chat .v4-prose-markdown h1,
    ms-code-assistant-chat .v4-prose-markdown h2,
    ms-code-assistant-chat .v4-prose-markdown h3,
    ms-code-assistant-chat .v4-prose-markdown h4,
    ms-code-assistant-chat ms-text-chunk,
    ms-code-assistant-chat ms-text-chunk p,
    ms-code-assistant-chat ms-text-chunk li,
    ms-code-assistant-chat ms-text-chunk blockquote,
    ms-code-assistant-chat ms-text-chunk h1,
    ms-code-assistant-chat ms-text-chunk h2,
    ms-code-assistant-chat ms-text-chunk h3,
    ms-code-assistant-chat ms-text-chunk h4,
    ms-code-assistant-chat .bubble.user,
    ms-code-assistant-chat .user-message,
    ms-code-assistant-chat .user-prompt,
    ms-code-assistant-chat [data-turn-role="user"] .turn-content,
    ms-code-assistant-chat [class*="user-turn"] .turn-content,
    ms-code-assistant-chat [class*="user"] ms-text-chunk,
    ms-code-assistant-chat ms-thought-chunk p,
    ms-code-assistant-chat ms-thought-chunk li,
    ms-code-assistant-chat ms-console-step-plan .step-title,
    ms-code-assistant-chat [data-gc-tr-applied="1"] {
      direction: rtl !important;
      text-align: right !important;
      unicode-bidi: plaintext !important;
    }
    ms-code-assistant-chat textarea::placeholder,
    ms-code-assistant-composer textarea::placeholder,
    textarea[data-gc-ph="1"]::placeholder,
    [data-gc-ph="1"][data-gc-empty="1"][data-placeholder]::before,
    [data-gc-ph="1"][data-gc-empty="1"] [data-placeholder]::before,
    [data-gc-ph="1"][data-gc-empty="1"] .is-editor-empty::before,
    [data-gc-ph="1"][data-gc-empty="1"] .is-empty::before {
      direction: rtl !important;
      text-align: right !important;
      unicode-bidi: plaintext !important;
    }
    [data-gc-ph="1"][data-gc-empty="1"][data-placeholder]::before,
    [data-gc-ph="1"][data-gc-empty="1"] [data-placeholder]::before,
    [data-gc-ph="1"][data-gc-empty="1"] .is-editor-empty::before,
    [data-gc-ph="1"][data-gc-empty="1"] .is-empty::before {
      content: "הרץ משימות, הגדר טריגרים, בקש כל פעולה" !important;
      float: right !important;
    }
    ms-code-assistant-chat ms-console-turn ul,
    ms-code-assistant-chat ms-console-turn ol,
    ms-code-assistant-chat .v4-prose-markdown ul,
    ms-code-assistant-chat .v4-prose-markdown ol,
    ms-code-assistant-chat ms-text-chunk ul,
    ms-code-assistant-chat ms-text-chunk ol {
      direction: rtl !important;
      text-align: right !important;
      padding-inline-start: 22px !important;
      padding-inline-end: 0 !important;
    }
    ms-code-assistant-chat textarea {
      unicode-bidi: plaintext !important;
    }
    ms-code-assistant-chat pre,
    ms-code-assistant-chat pre *,
    ms-code-assistant-chat code,
    ms-code-assistant-chat .inline-code,
    ms-code-assistant-chat kbd,
    ms-code-assistant-chat samp,
    ms-code-assistant-chat .code-block,
    ms-code-assistant-chat [class*="code-block"],
    ms-code-assistant-chat [class*="code-container"],
    ms-code-assistant-chat .command-output,
    ms-code-assistant-chat .command-preview {
      direction: ltr !important;
      text-align: left !important;
      unicode-bidi: isolate !important;
    }
    .gc-welcome-hidden {
      display: none !important;
      visibility: hidden !important;
      pointer-events: none !important;
    }
    .zero-state[data-gc-welcome-host="1"] {
      display: flex !important;
      flex-direction: column !important;
      align-items: center !important;
      justify-content: center !important;
      width: 100% !important;
      min-height: 260px !important;
    }
    #gc-newchat-welcome {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      text-align: center;
      direction: rtl;
      width: 100%;
      max-width: 560px;
      margin: auto;
      padding: 24px 16px 28px;
      box-sizing: border-box;
      user-select: none;
    }
    .gc-welcome-star {
      width: 56px;
      height: 56px;
      color: #8e9299;
      margin-bottom: 14px;
      flex-shrink: 0;
    }
    html.gc-dark .gc-welcome-star {
      color: #9aa0a6;
    }
    .gc-welcome-title {
      font-size: 20px;
      font-weight: 600;
      line-height: 1.35;
      color: #1f2937;
      margin: 0 0 6px;
    }
    html.gc-dark .gc-welcome-title {
      color: #e8eaed;
    }
    .gc-welcome-sub {
      font-size: 13.5px;
      font-weight: 400;
      line-height: 1.45;
      color: #5f6368;
      margin: 0 0 20px;
    }
    html.gc-dark .gc-welcome-sub {
      color: #9aa0a6;
    }
    .gc-welcome-chips {
      display: flex;
      flex-wrap: wrap;
      justify-content: center;
      align-items: center;
      gap: 10px;
      width: 100%;
      max-width: 500px;
      direction: rtl;
    }
    .gc-welcome-chip {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      padding: 9px 16px;
      border-radius: 999px;
      border: 1px solid #e0e3e7;
      background: #ffffff;
      color: #1f2937;
      font-family: inherit;
      font-size: 13.5px;
      font-weight: 500;
      line-height: 1.25;
      cursor: pointer;
      box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
      transition: background 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease, transform 0.12s ease;
    }
    .gc-welcome-chip:hover {
      background: #f8fafc;
      border-color: #cbd5e1;
      box-shadow: 0 2px 6px rgba(0, 0, 0, 0.06);
    }
    .gc-welcome-chip:active {
      transform: scale(0.98);
    }
    .gc-welcome-chip svg {
      width: 15px;
      height: 15px;
      flex-shrink: 0;
      color: #2563eb;
    }
    html.gc-dark .gc-welcome-chip {
      background: #28292c;
      border-color: #3c4043;
      color: #e8eaed;
      box-shadow: 0 1px 2px rgba(0, 0, 0, 0.2);
    }
    html.gc-dark .gc-welcome-chip:hover {
      background: #303134;
      border-color: #5f6368;
    }
    html.gc-dark .gc-welcome-chip svg {
      color: #60a5fa;
    }
  `;
  const ensureStyle = () => {
    try {
      const target = document.head || document.documentElement;
      if (!target) return false;
      let st = document.getElementById("gc-chat-only-style");
      if (!st) {
        st = document.createElement("style");
        st.id = "gc-chat-only-style";
        target.appendChild(st);
      }
      if (st.textContent !== CSS_TEXT) st.textContent = CSS_TEXT;
      return true;
    } catch (_) {
      return false;
    }
  };
  ensureStyle();

  if (window.__GC_CHAT_LOCK_INSTALLED__) {
    applyChatDarkTheme(window.__GC_DARK_THEME__);
    try { runDomMaintenance && runDomMaintenance(); } catch (_) {}
    if (typeof window.__gcSetTranslateThoughts === "function") {
      try { window.__gcSetTranslateThoughts(__GC_TR_INIT__); } catch (_) {}
    }
    return;
  }

  // 4. SPA route lock: keep user inside the active /apps/<id> chat
  const isAllowedRoute = (urlArg) => {
    const aid = String(window.__GC_ALLOWED_APP_ID__ || "").trim();
    if (!aid) return true;
    try {
      const u = new URL(String(urlArg || location.href), location.href);
      if (u.hostname !== "aistudio.google.com") return false;
      return u.pathname.includes("/apps/" + aid);
    } catch (_) { return false; }
  };
  try {
    const origPush = history.pushState;
    const origReplace = history.replaceState;
    history.pushState = function (s, t, u) {
      if (u !== undefined && u !== null && !isAllowedRoute(u)) return;
      return origPush.apply(this, arguments);
    };
    history.replaceState = function (s, t, u) {
      if (u !== undefined && u !== null && !isAllowedRoute(u)) return;
      return origReplace.apply(this, arguments);
    };
  } catch (_) {}

  document.addEventListener("click", (e) => {
    const target = e.target;
    if (!target || !target.closest) return;
    if (target.closest("[data-test-id=\"back-button\"], a[routerlink=\"/apps\"], ms-build-mode-toggle, ms-console-subheader, ms-console-embed .page-header")) {
      e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation(); return;
    }
    const link = target.closest("a[href]");
    if (link) {
      const href = link.getAttribute("href") || "";
      if (href && !href.startsWith("#") && !isAllowedRoute(link.href)) {
        e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation();
      }
    }
  }, true);

  // 5. Aesthetic cleanup: Model settings popup (keep only Chat + Integrations) & composer suggestions
  const HIDE_TAB_LABELS = new Set(["share", "publish", "versions", "github", "secrets"]);
  const ARROW_ICON_NAMES = new Set([
    "chevron_left", "chevron_right", "navigate_before", "navigate_next",
    "arrow_back_ios", "arrow_back_ios_new", "arrow_forward_ios", "keyboard_arrow_left", "keyboard_arrow_right"
  ]);
  const cleanNormTab = (txt) => String(txt || "")
    .replace(/[•·\u2022]/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();

  const cleanModelSettingsMenu = () => {
    const hScrolls = Array.from(document.querySelectorAll(
      ".cdk-overlay-pane ms-horizontal-scroll, .ms-sliding-right-panel-dialog ms-horizontal-scroll, ms-horizontal-scroll"
    ));
    for (const hs of hScrolls) {
      const content = hs.querySelector(".content-container") || hs;
      const btns = Array.from(hs.querySelectorAll("button, a, [role=\"tab\"]"));
      const hasSettingsTab = btns.some((b) => {
        const lbl = cleanNormTab(b.innerText);
        return lbl === "chat" || HIDE_TAB_LABELS.has(lbl) || lbl.startsWith("integ");
      });
      if (!hasSettingsTab) continue;
      const sc = hs.querySelector(".scroll-container");
      if (sc) {
        sc.classList.remove("show-right-gradient", "show-left-gradient");
        sc.classList.add("gc-clean-tabbar");
        try { sc.scrollLeft = 0; } catch (_) {}
      }
      content.classList.add("gc-clean-tabbar");
      try { content.scrollLeft = 0; } catch (_) {}
      for (const btn of btns) {
        const lbl = cleanNormTab(btn.innerText);
        const ar = String(btn.getAttribute("aria-label") || "").toLowerCase();
        if (btn.classList.contains("chevron-btn") || ar.includes("scroll")) {
          btn.classList.add("gc-hide-el");
          continue;
        }
        if (HIDE_TAB_LABELS.has(lbl)) {
          btn.classList.add("gc-hide-el");
          continue;
        }
        if (lbl === "chat" || lbl.startsWith("integ")) {
          btn.classList.add("gc-clean-tabitem");
          btn.querySelectorAll("span, div").forEach((ch) => ch.classList.add("gc-clean-tabitem"));
        }
      }
    }

    const panes = Array.from(document.querySelectorAll(
      ".cdk-overlay-pane, [role=\"dialog\"], .mat-mdc-dialog-container, ms-console-editor-settings, ms-settings-dialog"
    ));
    for (const pane of panes) {
      if (pane.querySelector("ms-horizontal-scroll")) continue;
      const items = Array.from(pane.querySelectorAll("button, a, [role=\"tab\"]"));
      if (items.length < 2) continue;
      let hasChatTab = false;
      let hasHideTab = false;
      let sampleTab = null;
      for (const el of items) {
        const lbl = cleanNormTab(el.innerText);
        if (lbl === "chat") { hasChatTab = true; sampleTab = el; }
        if (HIDE_TAB_LABELS.has(lbl)) { hasHideTab = true; if (!sampleTab) sampleTab = el; }
      }
      if (!hasChatTab && !hasHideTab) continue;
      if (!sampleTab) continue;

      let bar = sampleTab.parentElement;
      for (let depth = 0; depth < 3 && bar; depth++) {
        const childTabs = Array.from(bar.querySelectorAll("button, a, [role=\"tab\"]"));
        const labels = childTabs.map((c) => cleanNormTab(c.innerText));
        if (labels.some((l) => l === "chat") || labels.some((l) => HIDE_TAB_LABELS.has(l))) {
          if (childTabs.length >= 2) break;
        }
        bar = bar.parentElement;
      }
      if (!bar) continue;

      bar.classList.add("gc-clean-tabbar");
      if (bar.parentElement) {
        bar.parentElement.classList.add("gc-clean-tabbar");
        try { bar.parentElement.scrollLeft = 0; } catch (_) {}
      }
      try { bar.scrollLeft = 0; } catch (_) {}

      const scope = bar.parentElement || bar;
      const scopeBtns = Array.from(scope.querySelectorAll("button, a, [role=\"tab\"]"));
      for (const btn of scopeBtns) {
        const lbl = cleanNormTab(btn.innerText);
        const ar = String(btn.getAttribute("aria-label") || "").toLowerCase();
        const tt = String(btn.getAttribute("mattooltip") || btn.getAttribute("title") || "").toLowerCase();
        const ic = Array.from(btn.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
          .map((i) => cleanNormTab(i.innerText))
          .join(" ");

        if (ar.includes("close") || tt.includes("close") || ic === "close" || ic === "clear" || lbl === "x" || lbl === "×") {
          continue;
        }
        if (HIDE_TAB_LABELS.has(lbl)) {
          btn.classList.add("gc-hide-el");
          continue;
        }
        if (
          ARROW_ICON_NAMES.has(ic) ||
          ARROW_ICON_NAMES.has(lbl) ||
          lbl === "<" || lbl === ">" ||
          ar.includes("scroll") || ar.includes("previous") || ar.includes("next")
        ) {
          btn.classList.add("gc-hide-el");
          continue;
        }
        if (lbl === "chat" || lbl.startsWith("integ")) {
          btn.classList.add("gc-clean-tabitem");
          btn.querySelectorAll("span, div").forEach((ch) => ch.classList.add("gc-clean-tabitem"));
        }
      }
    }
  };

  const TURN_EXCLUDE_SEL = ".turn, ms-chat-turn, ms-console-turn, ms-expandable-turn, .turn-container, ms-console-assistant-response, ms-thought-chunk, mat-expansion-panel, ms-text-chunk, ms-console-step-plan, [class*=\"thought\"], [class*=\"thinking\"]";
  const COMPOSER_INPUT_SEL = "ms-code-assistant-composer textarea, ms-code-assistant-chat textarea, textarea[placeholder*='Make changes' i], textarea[placeholder*='Describe' i], textarea[placeholder*='Ask' i], [contenteditable='true'], [contenteditable='plaintext-only'], [contenteditable=''], [role='textbox']";
  const COMPOSER_SAFE_SEL = "textarea, [contenteditable], [role=\"textbox\"], ms-stt-button, ms-add-media-menu, [data-test-id=\"send-message-button\"], ms-model-selector, [data-test-id*=\"model\"], button[aria-label*=\"model\" i], mat-select";
  const findComposerInput = (rootEl) => {
    const scope = rootEl || document;
    const list = Array.from(scope.querySelectorAll(COMPOSER_INPUT_SEL));
    for (const el of list) {
      if (!el || el === document.body || el.closest(TURN_EXCLUDE_SEL) || el.closest(".header") || el.closest("[data-gc-welcome='1']")) continue;
      const r = el.getBoundingClientRect();
      if (r.width > 40 && r.height > 10) return el;
    }
    return null;
  };

  const hideComposerSuggestions = () => {
    document.querySelectorAll(
      "ms-suggested-prompts, ms-suggestion-chips, ms-prompt-suggestions, ms-composer-suggestions, [aria-label=\"Suggestions\"], [aria-label=\"Add AI features\"], ms-code-assistant-composer [class*=\"suggestion\"], ms-code-assistant-composer [class*=\"suggested\"], ms-code-assistant-chat [class*=\"suggestion-chip\"], ms-code-assistant-chat [class*=\"prompt-chip\"], ms-code-assistant-chat [class*=\"prompt-suggestions\"]"
    ).forEach((el) => {
      if (!el.closest("[data-gc-welcome=\"1\"]") && !el.closest(TURN_EXCLUDE_SEL) && !el.querySelector(COMPOSER_SAFE_SEL)) {
        el.classList.add("gc-hide-el");
      }
    });

    const ta = findComposerInput(document);
    if (!ta) return;
    const taRect = ta.getBoundingClientRect();
    if (taRect.width <= 0) return;

    const btnScope = document.querySelector("ms-code-assistant-chat, ms-console-embed .console-left-panel") || document;
    const btns = Array.from(btnScope.querySelectorAll("button, [role=\"button\"]"));
    for (const btn of btns) {
      if (btn.classList.contains("gc-hide-el")) continue;
      if (btn.closest("[data-gc-welcome=\"1\"]") || btn.closest("[data-gc-welcome-host=\"1\"]")) continue;
      if (btn.closest(TURN_EXCLUDE_SEL) || btn.closest(".header")) continue;
      if (btn.matches(COMPOSER_SAFE_SEL) || btn.closest("ms-model-selector, ms-add-media-menu, ms-stt-button")) continue;
      const r = btn.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      if (r.bottom > taRect.top + 8 || r.top < taRect.top - 180) continue;

      const txt = cleanNormTab(btn.innerText);
      const aria = cleanNormTab(btn.getAttribute("aria-label") || btn.getAttribute("mattooltip") || "");
      const ic = Array.from(btn.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
        .map((i) => cleanNormTab(i.innerText))
        .join(" ");
      const isSuggestionBtn = (
        txt.includes("ai features") ||
        txt.includes("grill me") ||
        txt.startsWith("add ") ||
        txt.startsWith("animate ") ||
        txt.startsWith("הוסף ") ||
        txt.startsWith("הוספת ") ||
        txt.includes("תכונות ai") ||
        ic.includes("lightbulb") ||
        ic.includes("tips_and_updates") ||
        aria.includes("suggest") ||
        aria.includes("dismiss") ||
        aria.includes("close suggestions")
      );
      if (!isSuggestionBtn) continue;

      let row = btn.parentElement;
      for (let d = 0; d < 6 && row && row.parentElement; d++) {
        const p = row.parentElement;
        if (p.querySelector(COMPOSER_SAFE_SEL) || p.closest(TURN_EXCLUDE_SEL) || p.querySelector(".header")) break;
        const pr = p.getBoundingClientRect();
        if (pr.height > 96 || pr.bottom > taRect.top + 8 || pr.top < taRect.top - 190) break;
        row = p;
      }
      const pillCy = r.top + r.height / 2;
      if (row && !row.querySelector(COMPOSER_SAFE_SEL) && !row.closest(TURN_EXCLUDE_SEL)) {
        row.classList.add("gc-hide-el");
      } else {
        btn.classList.add("gc-hide-el");
      }
      for (const sib of btns) {
        if (sib === btn || sib.classList.contains("gc-hide-el")) continue;
        if (sib.closest("[data-gc-welcome='1']") || sib.closest("[data-gc-welcome-host='1']")) continue;
        if (sib.closest(TURN_EXCLUDE_SEL) || sib.closest(".header")) continue;
        if (sib.matches(COMPOSER_SAFE_SEL) || sib.closest("ms-model-selector, ms-add-media-menu, ms-stt-button")) continue;
        const sr = sib.getBoundingClientRect();
        if (sr.width <= 0 || sr.height <= 0 || sr.bottom > taRect.top + 8) continue;
        const sibCy = sr.top + sr.height / 2;
        if (Math.abs(sibCy - pillCy) <= 18) {
          sib.classList.add("gc-hide-el");
        }
      }
    }
  };

  // 6. Thoughts, Task Checklist & Assistant Chat Hebrew translation
  const TR_CACHE = new Map();
  const ORIG_TEXT_MAP = new WeakMap();
  const TRACKED_NODES = new Set();
  const PENDING_TEXTS = new Set();
  const INFLIGHT_TEXTS = new Set();
  const FAILED_RETRY_AT = new Map();
  let reqSeq = 0;
  let flushTimer = null;

  const translateDurationHe = (dur) => String(dur || "")
    .replace(/(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\b/gi, "$1 דק׳")
    .replace(/(\d+(?:\.\d+)?)\s*(?:seconds?|secs?)\b/gi, "$1 שניות")
    .replace(/(\d+(?:\.\d+)?)\s*m\b/gi, "$1 דק׳")
    .replace(/(\d+(?:\.\d+)?)\s*s\b/gi, "$1 שנ׳")
    .trim();

  const STATIC_HE = {
    "thinking process": "תהליך חשיבה",
    "thoughts": "מחשבות",
    "thought": "מחשבה",
    "thinking": "חושב כעת...",
    "action history": "היסטוריית פעולות",
    "ran command": "הריץ פקודה",
    "running command": "מריץ פקודה",
    "run command": "הרצת פקודה",
    "working": "עובד",
    "built": "נבנה",
    "completed": "הושלם",
    "done": "בוצע",
    "running": "פועל כעת...",
    "analyzed code": "ניתח קוד",
    "analyzed the codebase": "ניתח את בסיס הקוד",
    "searched code": "חיפש בקוד",
    "read file": "קרא קובץ",
    "edited file": "ערך קובץ",
    "created file": "יצר קובץ",
    "show details": "הצג פרטים",
    "hide details": "הסתר פרטים",
    "explored files, ran commands, edited files": "סקר קבצים, הריץ פקודות וערך קבצים"
  };

  const instantHe = (raw) => {
    const low = String(raw || "").trim().toLowerCase();
    if (!low) return null;
    if (STATIC_HE[low]) return STATIC_HE[low];
    let m = low.match(/^thought\s+for\s+(.+)$/);
    if (m) return "חשב במשך " + translateDurationHe(m[1]);
    m = low.match(/^ran\s+for\s+(.+)$/);
    if (m) return "רץ במשך " + translateDurationHe(m[1]);
    m = low.match(/^worked\s+for\s+(.+)$/);
    if (m) return "עבד במשך " + translateDurationHe(m[1]);
    m = low.match(/^running\s+for\s+(.+)$/);
    if (m) return "רץ כבר " + translateDurationHe(m[1]);
    m = low.match(/^thinking\s+for\s+(.+)$/);
    if (m) return "חושב כבר " + translateDurationHe(m[1]);
    m = low.match(/^edited\s+(\d+)\s+files?$/);
    if (m) return "ערך " + m[1] + " קבצים";
    return null;
  };

  const THOUGHT_PRIMARY_SEL = [
    "ms-thought-chunk",
    "ms-expandable-turn",
    "ms-chat-step",
    "mat-expansion-panel",
    "details",
    "ms-console-step-plan",
    "[data-testid=\"step-plan\"]",
    "ms-step-plan",
    "ms-task-plan",
    "ms-progress-steps",
    ".expanded-thoughts",
    ".model-thought-toggle",
    "[class*=\"thought\"]",
    "[class*=\"thinking\"]",
    "[class*=\"step-plan\"]",
    "[class*=\"step-list\"]",
    "[class*=\"action-history\"]",
    "[class*=\"tool-call\"]",
    // Assistant chat response messages as well
    "ms-console-assistant-response",
    "ms-console-turn",
    "ms-chat-turn",
    "ms-text-chunk",
    ".v4-prose-markdown",
    "ms-cmark-node",
    "[data-turn-role=\"model\"]",
    "[data-turn-role=\"assistant\"]",
    "[class*=\"model-turn\"]",
    "[class*=\"assistant-message\"]",
    ".model-response",
    ".turn.output",
    ".bubble.model"
  ].join(", ");

  const NEVER_TR_SEL = [
    "pre", "code", ".inline-code", "kbd", "samp", "svg", "mat-icon", ".material-icons", ".material-symbols-outlined",
    "script", "style", "textarea", "input", "select", "[contenteditable=\"true\"]", "[contenteditable=\"plaintext-only\"]",
    "[class*=\"code-block\"]", "[class*=\"code-container\"]",
    ".command-output", ".command-preview", ".visually-hidden",
    ".header", "ms-model-selector", "ms-add-media-menu", "ms-stt-button",
    "ms-code-assistant-composer", ".cdk-overlay-pane",
    "[data-gc-no-tr=\"1\"]", "[data-gc-welcome=\"1\"]", "[class*=\"feedback\"]", "[class*=\"attachment\"]", "[class*=\"file-chip\"]"
  ].join(", ");

  const isUserTurnElement = (el) => {
    if (el.closest(".turn.input, .bubble.user, [data-turn-role=\"user\"], [class*=\"user-turn\"], [class*=\"user-message\"], .user-prompt")) {
      return true;
    }
    const turn = el.closest("ms-chat-turn, .turn, .turn-container");
    if (!turn) return false;
    const role = String(turn.getAttribute("data-turn-role") || turn.getAttribute("data-role") || "").toLowerCase();
    const cls = String(turn.className || "").toLowerCase();
    return role === "user" || cls.includes("user") || cls.includes("input");
  };

  const isEligibleThoughtOrTaskNode = (el) => {
    if (!el || el.closest(NEVER_TR_SEL)) return false;
    if (isUserTurnElement(el)) return false;
    return Boolean(el.closest(THOUGHT_PRIMARY_SEL));
  };

  const shouldTranslateString = (raw) => {
    const t = String(raw || "").trim();
    if (t.length < 2) return false;
    const en = t.match(/[A-Za-z]/g);
    if (!en || en.length < 2) return false;
    const he = t.match(/[\u0590-\u05FF]/g);
    if (he && he.length >= 2 && he.length >= en.length * 0.45) return false;
    if (/^gemini\s+[\w.-]+$/i.test(t)) return false;
    if (/^(image|remove file|copy|edit|delete|share|publish|versions|github|secrets|chat|integrations|default|cancel|close|ok|yes|no)$/i.test(t)) return false;
    if (/\.(png|jpe?g|webp|gif|svg|pdf|py|ts|tsx|js|jsx|html|css|json)$/i.test(t) && !t.includes(" ")) return false;
    if (instantHe(t)) return true;
    if (!t.includes(" ")) return false;
    if (/^(https?:\/\/|\/|[A-Za-z]:\\)/.test(t)) return false;
    if (/^\d+[\d.,:\s%-]*$/.test(t)) return false;
    return true;
  };

  const applyTranslatedValue = (node, orig, translated) => {
    if (!node || !node.isConnected || !translated || translated === orig) return;
    const cur = node.nodeValue || "";
    const leading = cur.match(/^\s*/)?.[0] || "";
    const trailing = cur.match(/\s*$/)?.[0] || "";
    node.nodeValue = leading + translated + trailing;
    const p = node.parentElement;
    if (p) p.setAttribute("data-gc-tr-applied", "1");
  };

  const restoreAllThoughts = () => {
    for (const node of Array.from(TRACKED_NODES)) {
      if (!node || !node.isConnected) {
        TRACKED_NODES.delete(node);
        continue;
      }
      const origRaw = ORIG_TEXT_MAP.get(node);
      if (typeof origRaw === "string") {
        node.nodeValue = origRaw;
      }
      const p = node.parentElement;
      if (p) p.removeAttribute("data-gc-tr-applied");
      ORIG_TEXT_MAP.delete(node);
      TRACKED_NODES.delete(node);
    }
    document.querySelectorAll("[data-gc-tr-applied]").forEach((el) => el.removeAttribute("data-gc-tr-applied"));
  };

  const flushTranslateQueue = () => {
    flushTimer = null;
    if (!window.__GC_TR_THOUGHTS__ || !PENDING_TEXTS.size) return;
    const nowMs = Date.now();
    const batch = [];
    for (const s of Array.from(PENDING_TEXTS)) {
      PENDING_TEXTS.delete(s);
      if (TR_CACHE.has(s) || INFLIGHT_TEXTS.has(s)) continue;
      const retryAt = FAILED_RETRY_AT.get(s) || 0;
      if (retryAt > nowMs) continue;
      INFLIGHT_TEXTS.add(s);
      batch.push(s);
      if (batch.length >= 25) break;
    }
    if (!batch.length) return;
    const rid = "tr_" + (++reqSeq);
    try {
      if (window.chrome && window.chrome.webview && typeof window.chrome.webview.postMessage === "function") {
        window.chrome.webview.postMessage(JSON.stringify({
          type: "gc_translate_thoughts",
          reqId: rid,
          texts: batch
        }));
      } else {
        for (const s of batch) INFLIGHT_TEXTS.delete(s);
      }
    } catch (_) {
      for (const s of batch) INFLIGHT_TEXTS.delete(s);
    }
    if (PENDING_TEXTS.size) {
      flushTimer = setTimeout(flushTranslateQueue, 200);
    }
  };

  const scanAndTranslateThoughts = () => {
    if (!window.__GC_TR_THOUGHTS__) return;
    const root = document.querySelector("ms-code-assistant-chat") || document.querySelector("ms-console-embed .console-left-panel");
    if (!root) return;
    const nowMs = Date.now();
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      const parent = node.parentElement;
      if (!parent || !isEligibleThoughtOrTaskNode(parent)) continue;
      const liveVal = node.nodeValue || "";
      const liveTrim = liveVal.trim();
      let origSaved = ORIG_TEXT_MAP.get(node);
      if (origSaved !== undefined) {
        const origTrim = origSaved.trim();
        const cachedTr = TR_CACHE.get(origTrim);
        // Handle streaming/updated text nodes replacing content with a new English string
        if (liveTrim && liveTrim !== origTrim && liveTrim !== cachedTr && shouldTranslateString(liveTrim)) {
          origSaved = liveVal;
          ORIG_TEXT_MAP.set(node, liveVal);
        }
      }
      const raw = origSaved !== undefined ? origSaved : liveVal;
      const trimmed = raw.trim();
      if (!shouldTranslateString(trimmed)) continue;

      if (origSaved === undefined) {
        ORIG_TEXT_MAP.set(node, raw);
        TRACKED_NODES.add(node);
      }
      const inst = instantHe(trimmed);
      if (inst) {
        TR_CACHE.set(trimmed, inst);
        if (liveTrim !== inst) applyTranslatedValue(node, trimmed, inst);
        continue;
      }
      if (TR_CACHE.has(trimmed)) {
        const tr = TR_CACHE.get(trimmed);
        if (tr && liveTrim !== tr) applyTranslatedValue(node, trimmed, tr);
        continue;
      }
      const retryAt = FAILED_RETRY_AT.get(trimmed) || 0;
      if (!INFLIGHT_TEXTS.has(trimmed) && retryAt <= nowMs) {
        PENDING_TEXTS.add(trimmed);
      }
    }
    if (PENDING_TEXTS.size && !flushTimer) {
      flushTimer = setTimeout(flushTranslateQueue, 110);
    }
  };

  window.__gcOnThoughtTranslations = (reqId, mapObj, failedList) => {
    const nowMs = Date.now();
    if (Array.isArray(failedList)) {
      for (const s of failedList) {
        INFLIGHT_TEXTS.delete(s);
        FAILED_RETRY_AT.set(s, nowMs + 10000);
      }
    }
    if (mapObj && typeof mapObj === "object") {
      for (const [src, dst] of Object.entries(mapObj)) {
        INFLIGHT_TEXTS.delete(src);
        FAILED_RETRY_AT.delete(src);
        if (dst && typeof dst === "string") TR_CACHE.set(src, dst);
      }
    }
    if (!window.__GC_TR_THOUGHTS__) return;
    for (const node of Array.from(TRACKED_NODES)) {
      if (!node || !node.isConnected) {
        TRACKED_NODES.delete(node);
        continue;
      }
      const orig = (ORIG_TEXT_MAP.get(node) || "").trim();
      if (orig && TR_CACHE.has(orig)) {
        applyTranslatedValue(node, orig, TR_CACHE.get(orig));
      }
    }
  };

  window.__gcSetTranslateThoughts = (enabled) => {
    const next = Boolean(enabled);
    window.__GC_TR_THOUGHTS__ = next;
    if (!next) {
      PENDING_TEXTS.clear();
      restoreAllThoughts();
    } else {
      scanAndTranslateThoughts();
    }
  };

  const GC_CHAT_PLACEHOLDER = "הרץ משימות, הגדר טריגרים, בקש כל פעולה";
  const isEnPlaceholderText = (s) => {
    const t = cleanNormTab(s);
    if (!t || t.length > 140) return false;
    return (
      t.includes("make changes") ||
      t.includes("add new features") ||
      t.includes("ask for anything") ||
      t.includes("describe the app") ||
      t.includes("what do you want to build")
    );
  };

  const applyCustomPlaceholder = () => {
    try {
      const tas = document.querySelectorAll(
        "ms-code-assistant-chat textarea, ms-code-assistant-composer textarea, textarea[placeholder*=\x27Describe\x27 i], textarea[placeholder*=\x27Make changes\x27 i], textarea[placeholder*=\x27Ask\x27 i], textarea[placeholder*=\x27Prompt\x27 i], textarea[placeholder*=\x27What do you want\x27 i]"
      );
      for (const ta of tas) {
        if (!ta) continue;
        ta.setAttribute("data-gc-ph", "1");
        const curPh = String(ta.getAttribute("placeholder") || ta.placeholder || "");
        if (curPh !== GC_CHAT_PLACEHOLDER) {
          ta.placeholder = GC_CHAT_PLACEHOLDER;
          ta.setAttribute("placeholder", GC_CHAT_PLACEHOLDER);
        }
        if (ta.style.direction) ta.style.direction = "";
        if (ta.style.textAlign) ta.style.textAlign = "";
      }
      const eds = document.querySelectorAll(
        "[contenteditable=\x27true\x27], [contenteditable=\x27plaintext-only\x27], [contenteditable=\x27\x27], [role=\x27textbox\x27]"
      );
      for (const ed of eds) {
        if (!ed || ed === document.body || ed.closest(TURN_EXCLUDE_SEL) || ed.closest(".header") || ed.closest("[data-gc-welcome=\x271\x27]")) continue;
        const edRect = ed.getBoundingClientRect();
        if (edRect.width <= 40 || edRect.height <= 10) continue;
        ed.setAttribute("data-gc-ph", "1");
        const rawTxt = (ed.innerText || ed.textContent || "").replace(/\u200b/g, "").trim();
        const isEmpty = !rawTxt || isEnPlaceholderText(rawTxt);
        ed.setAttribute("data-gc-empty", isEmpty ? "1" : "0");
        if (ed.style.direction) ed.style.direction = "";
        if (ed.style.textAlign) ed.style.textAlign = "";
        const phNodes = [ed, ...Array.from(ed.querySelectorAll("[data-placeholder], [aria-placeholder]"))];
        for (const node of phNodes) {
          if (node.hasAttribute("data-placeholder") && node.getAttribute("data-placeholder") !== GC_CHAT_PLACEHOLDER) {
            node.setAttribute("data-placeholder", GC_CHAT_PLACEHOLDER);
          }
          if (node.hasAttribute("aria-placeholder") && node.getAttribute("aria-placeholder") !== GC_CHAT_PLACEHOLDER) {
            node.setAttribute("aria-placeholder", GC_CHAT_PLACEHOLDER);
          }
        }
        if (ed.hasAttribute("placeholder") && ed.getAttribute("placeholder") !== GC_CHAT_PLACEHOLDER) {
          ed.setAttribute("placeholder", GC_CHAT_PLACEHOLDER);
        }
        if (ed.hasAttribute("aria-label") && isEnPlaceholderText(ed.getAttribute("aria-label"))) {
          ed.setAttribute("aria-label", GC_CHAT_PLACEHOLDER);
        }
        const compBox = ed.closest("ms-code-assistant-composer") || ed.parentElement;
        if (compBox) {
          for (const phEl of Array.from(compBox.querySelectorAll("span, div, p"))) {
            if (phEl === ed || ed.contains(phEl) || phEl.contains(ed)) continue;
            if (phEl.closest(TURN_EXCLUDE_SEL) || phEl.closest("button")) continue;
            if (phEl.children.length > 0) continue;
            if (isEnPlaceholderText(phEl.textContent || "")) {
              phEl.textContent = GC_CHAT_PLACEHOLDER;
              phEl.style.direction = "rtl";
              phEl.style.textAlign = "right";
            }
          }
        }
      }
      document.querySelectorAll("ms-code-assistant-composer [data-placeholder], ms-code-assistant-composer [aria-placeholder], ms-code-assistant-chat [data-placeholder], ms-code-assistant-chat [aria-placeholder]").forEach((node) => {
        if (node.closest(TURN_EXCLUDE_SEL) || node.closest(".header")) return;
        if (node.hasAttribute("data-placeholder") && node.getAttribute("data-placeholder") !== GC_CHAT_PLACEHOLDER) {
          node.setAttribute("data-placeholder", GC_CHAT_PLACEHOLDER);
        }
        if (node.hasAttribute("aria-placeholder") && node.getAttribute("aria-placeholder") !== GC_CHAT_PLACEHOLDER) {
          node.setAttribute("aria-placeholder", GC_CHAT_PLACEHOLDER);
        }
      });
    } catch (_) {}
  };

  const GC_WELCOME_ITEMS = [
    {
      label: "ארגון וטיפול בקבצים",
      prompt: "סרוק את תיקיית ההורדות שלי, הצע חלוקה מסודרת לתיקיות לפי סוגי קבצים ובצע רק אחרי אישור שלי.",
      paths: [["path", { d: "M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z" }]]
    },
    {
      label: "משימה בדפדפן ברקע",
      prompt: "פתח בדפדפן הפנימי את [כתובת האתר], חפש מידע על [נושא] והצג לי סיכום קצר.",
      paths: [
        ["circle", { cx: "12", cy: "12", r: "10" }],
        ["line", { x1: "2", y1: "12", x2: "22", y2: "12" }],
        ["path", { d: "M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z" }]
      ]
    },
    {
      label: "יצירת טריגר אוטומטי",
      prompt: "הגדר לי טריגר אוטומטי שירוץ בכל [יום / שעה] ויבצע: [תאר את המשימה].",
      paths: [
        ["circle", { cx: "12", cy: "12", r: "10" }],
        ["polyline", { points: "12 6 12 12 16 14" }]
      ]
    },
    {
      label: "ניתוח קובץ או מדיה",
      prompt: "קרא ונתח את הקובץ [הדבק נתיב או גרור תמונה / PDF / סרטון לכאן] וסכם לי את הנקודות החשובות.",
      paths: [
        ["path", { d: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" }],
        ["polyline", { points: "14 2 14 8 20 8" }],
        ["circle", { cx: "11.5", cy: "14.5", r: "2.5" }],
        ["line", { x1: "13.5", y1: "16.5", x2: "16", y2: "19" }]
      ]
    }
  ];

  const fillComposerPrompt = (promptText) => {
    try {
      const found = findComposerInput(document);
      const ta = found && found.tagName === "TEXTAREA" ? found : document.querySelector(
        "ms-code-assistant-composer textarea, ms-code-assistant-chat textarea, textarea[data-gc-ph=\x271\x27], textarea"
      );
      const ce = !ta ? (found || document.querySelector("[contenteditable=\x27true\x27], [contenteditable=\x27plaintext-only\x27], [role=\x27textbox\x27]")) : null;
      const el = ta || ce;
      if (!el) return;
      el.focus();
      if (ta) {
        const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set;
        if (setter) setter.call(ta, promptText);
        else ta.value = promptText;
        try {
          ta.dispatchEvent(new InputEvent("input", { bubbles: true, cancelable: true, data: promptText, inputType: "insertText" }));
        } catch (_) {
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        }
        ta.dispatchEvent(new Event("change", { bubbles: true }));
        try {
          ta.setSelectionRange(promptText.length, promptText.length);
        } catch (_) {}
      } else if (ce) {
        ce.style.direction = "";
        ce.style.textAlign = "";
        ce.setAttribute("data-gc-empty", "0");
        let inserted = false;
        try {
          const sel = window.getSelection();
          const range = document.createRange();
          range.selectNodeContents(ce);
          sel.removeAllRanges();
          sel.addRange(range);
          if (document.execCommand) {
            inserted = document.execCommand("insertText", false, promptText);
          }
        } catch (_) {}
        if (!inserted) {
          ce.textContent = promptText;
          ce.dispatchEvent(new InputEvent("input", { bubbles: true, data: promptText, inputType: "insertText" }));
        }
      }
      try { applyCustomPlaceholder(); } catch (_) {}
    } catch (_) {}
  };

  const createSvgIcon = (shapes) => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    for (const [tag, attrs] of shapes) {
      const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
      svg.appendChild(node);
    }
    return svg;
  };

  const createWelcomeElement = () => {
    const wrap = document.createElement("div");
    wrap.id = "gc-newchat-welcome";
    wrap.setAttribute("data-gc-welcome", "1");
    wrap.setAttribute("data-gc-no-tr", "1");
    wrap.setAttribute("dir", "rtl");

    const star = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    star.setAttribute("class", "gc-welcome-star");
    star.setAttribute("viewBox", "0 0 48 48");
    star.setAttribute("fill", "none");
    star.setAttribute("aria-hidden", "true");
    const starPath = document.createElementNS("http://www.w3.org/2000/svg", "path");
    starPath.setAttribute("d", "M24 4C24.9 14.4 33.6 23.1 44 24C33.6 24.9 24.9 33.6 24 44C23.1 33.6 14.4 24.9 4 24C14.4 23.1 23.1 14.4 24 4Z");
    starPath.setAttribute("stroke", "currentColor");
    starPath.setAttribute("stroke-width", "1.4");
    starPath.setAttribute("stroke-linejoin", "round");
    star.appendChild(starPath);
    wrap.appendChild(star);

    const title = document.createElement("div");
    title.className = "gc-welcome-title";
    title.textContent = "מה תרצה שנבצע במחשב היום?";
    wrap.appendChild(title);

    const sub = document.createElement("div");
    sub.className = "gc-welcome-sub";
    sub.textContent = "הקלד משימה חופשית, הדמיון הוא הגבול שלך";
    wrap.appendChild(sub);

    const chips = document.createElement("div");
    chips.className = "gc-welcome-chips";
    for (const item of GC_WELCOME_ITEMS) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "gc-welcome-chip";
      btn.setAttribute("data-gc-welcome", "1");
      btn.appendChild(createSvgIcon(item.paths));
      const sp = document.createElement("span");
      sp.textContent = item.label;
      btn.appendChild(sp);
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        e.stopImmediatePropagation();
        fillComposerPrompt(item.prompt);
      }, true);
      chips.appendChild(btn);
    }
    wrap.appendChild(chips);
    return wrap;
  };

  const setupNewChatWelcome = () => {
    const chatRoot = document.querySelector("ms-code-assistant-chat") || document.querySelector("ms-console-embed .console-left-panel") || document.body;
    if (!chatRoot) {
      const stray = document.getElementById("gc-newchat-welcome");
      if (stray) stray.remove();
      return;
    }

    const turnEls = Array.from(chatRoot.querySelectorAll(
      "ms-console-turn, ms-chat-turn, .turn-container .turn, .user-prompt-container, .model-prompt-container, ms-console-assistant-response, [data-turn-role], [data-message-author-role]"
    ));
    const hasTurns = turnEls.some((el) => {
      const r = el.getBoundingClientRect();
      return r.height > 8 && (el.innerText || "").trim().length > 0;
    });

    if (hasTurns) {
      const existing = document.getElementById("gc-newchat-welcome");
      if (existing) existing.remove();
      chatRoot.querySelectorAll("[data-gc-welcome-host=\x271\x27]").forEach((el) => el.removeAttribute("data-gc-welcome-host"));
      chatRoot.querySelectorAll(".gc-welcome-hidden").forEach((el) => el.classList.remove("gc-welcome-hidden"));
      return;
    }

    const ta = findComposerInput(chatRoot);
    if (!ta) return;
    const taRect = ta.getBoundingClientRect();
    if (taRect.width <= 0) return;

    const isSafeCandidate = (el) => {
      if (!el || el.closest("[data-gc-welcome=\x271\x27]")) return false;
      if (el.closest("ms-code-assistant-composer")) return false;
      if (el.closest(".header")) return false;
      if (el.closest(TURN_EXCLUDE_SEL)) return false;
      if (el.querySelector(COMPOSER_SAFE_SEL)) return false;
      return true;
    };

    const chipBtns = [];
    for (const btn of Array.from(chatRoot.querySelectorAll("button"))) {
      if (!isSafeCandidate(btn)) continue;
      const r = btn.getBoundingClientRect();
      if (r.width <= 20 || r.height <= 16) continue;
      if (r.top <= 20 || r.bottom >= taRect.top - 10) continue;
      const txt = cleanNormTab(btn.innerText);
      if (txt.length >= 2) chipBtns.push(btn);
    }

    const existingHost = chatRoot.querySelector("[data-gc-welcome-host=\x271\x27]");
    if (
      existingHost &&
      !existingHost.classList.contains("chat-stage") &&
      !existingHost.classList.contains("output-container") &&
      !existingHost.querySelector(".header") &&
      !existingHost.querySelector(COMPOSER_SAFE_SEL)
    ) {
      for (const ch of Array.from(existingHost.children)) {
        if (ch.id === "gc-newchat-welcome" || ch.getAttribute("data-gc-welcome") === "1") continue;
        if (!ch.classList.contains("gc-welcome-hidden")) ch.classList.add("gc-welcome-hidden");
      }
      for (const b of chipBtns) {
        if (!existingHost.contains(b)) b.classList.add("gc-welcome-hidden");
      }
      if (!existingHost.querySelector("#gc-newchat-welcome")) {
        const old = document.getElementById("gc-newchat-welcome");
        if (old) old.remove();
        existingHost.appendChild(createWelcomeElement());
      }
      return;
    }

    if (existingHost) {
      existingHost.removeAttribute("data-gc-welcome-host");
      chatRoot.querySelectorAll(".gc-welcome-hidden").forEach((el) => el.classList.remove("gc-welcome-hidden"));
    }

    let welcomeBox = null;
    const zeroState = chatRoot.querySelector(".zero-state, [class*=\"zero-state\"], [class*=\"empty-state\"]");
    if (zeroState && isSafeCandidate(zeroState) && !zeroState.querySelector(".header")) {
      welcomeBox = zeroState;
    }

    let headingEl = null;
    if (!welcomeBox) {
      for (const el of Array.from(chatRoot.querySelectorAll("p, h1, h2, h3, span, div"))) {
        if (!isSafeCandidate(el)) continue;
        const t = cleanNormTab(el.innerText);
        if (!t || t.length > 260) continue;
        if (t.includes("add new features") || t.includes("easily modify") || t.includes("modify this app") || t.includes("with a prompt") || t.includes("suggestions below")) {
          headingEl = el;
        }
      }
      if (!headingEl && chipBtns.length === 0) return;
      const anchor = headingEl || chipBtns[0];
      welcomeBox = anchor;
      let cur = anchor.parentElement;
      for (let d = 0; d < 5 && cur && cur !== chatRoot && cur.tagName !== "MS-CODE-ASSISTANT-CHAT"; d++) {
        if (cur.classList.contains("chat-stage") || cur.classList.contains("container") || cur.classList.contains("output-container")) break;
        if (cur.querySelector(".header, ms-code-assistant-composer, " + COMPOSER_SAFE_SEL)) break;
        if (cur.closest(TURN_EXCLUDE_SEL)) break;
        const cr = cur.getBoundingClientRect();
        const hasChips = chipBtns.length === 0 || chipBtns.every((b) => cur.contains(b));
        const hasHead = !headingEl || cur.contains(headingEl);
        welcomeBox = cur;
        if (cur.classList.contains("zero-state") || (hasChips && hasHead && cur.querySelector("svg, .sparkle-icon, .ms-custom-icon") && cr.height > 60)) {
          break;
        }
        cur = cur.parentElement;
      }
    }

    if (!welcomeBox || welcomeBox === chatRoot || welcomeBox.querySelector(".header") || welcomeBox.querySelector(COMPOSER_SAFE_SEL)) {
      if (headingEl) headingEl.classList.add("gc-welcome-hidden");
      for (const b of chipBtns) b.classList.add("gc-welcome-hidden");
      const targetParent = (headingEl && headingEl.parentElement) || (chipBtns[0] && chipBtns[0].parentElement);
      if (targetParent) {
        const headTop = headingEl ? headingEl.getBoundingClientRect().top : taRect.top;
        for (const svgEl of Array.from(targetParent.querySelectorAll("svg"))) {
          if (svgEl.closest("[data-gc-welcome=\x271\x27]") || svgEl.closest("button") || svgEl.closest(COMPOSER_SAFE_SEL)) continue;
          const sr = svgEl.getBoundingClientRect();
          if (sr.height >= 24 && sr.height <= 96 && sr.bottom <= headTop + 24) {
            const holder = svgEl.parentElement && svgEl.parentElement !== targetParent && svgEl.parentElement.children.length === 1 ? svgEl.parentElement : svgEl;
            holder.classList.add("gc-welcome-hidden");
          }
        }
        if (!targetParent.querySelector("#gc-newchat-welcome")) {
          const old = document.getElementById("gc-newchat-welcome");
          if (old) old.remove();
          targetParent.insertBefore(createWelcomeElement(), headingEl || chipBtns[0]);
        }
      }
      return;
    }

    welcomeBox.classList.remove("gc-hide-el");
    welcomeBox.classList.remove("gc-welcome-hidden");
    welcomeBox.setAttribute("data-gc-welcome-host", "1");
    for (const ch of Array.from(welcomeBox.children)) {
      if (ch.id === "gc-newchat-welcome" || ch.getAttribute("data-gc-welcome") === "1") continue;
      ch.classList.add("gc-welcome-hidden");
    }
    for (const b of chipBtns) {
      if (!welcomeBox.contains(b)) b.classList.add("gc-welcome-hidden");
    }
    if (!welcomeBox.querySelector("#gc-newchat-welcome")) {
      const old = document.getElementById("gc-newchat-welcome");
      if (old) old.remove();
      welcomeBox.appendChild(createWelcomeElement());
    }
  };

  let _chatModeEnsured = false;
  let _maintenanceScheduled = false;
  const runDomMaintenance = () => {
    _maintenanceScheduled = false;
    ensureStyle();
    applyChatDarkTheme(window.__GC_DARK_THEME__);
    if (!_chatModeEnsured) {
      const chatBtn = document.querySelector("[data-test-id=\"chat-mode-btn\"]");
      if (chatBtn && !chatBtn.classList.contains("active")) {
        _chatModeEnsured = true;
        try { chatBtn.click(); } catch (_) {}
      }
    }
    try { applyCustomPlaceholder(); } catch (_) {}
    try { cleanModelSettingsMenu(); } catch (_) {}
    try { setupNewChatWelcome(); } catch (_) {}
    try { hideComposerSuggestions(); } catch (_) {}
    try { if (window.__GC_TR_THOUGHTS__) scanAndTranslateThoughts(); } catch (_) {}
    try { sendChatLoadedSignal(); } catch (_) {}
  };

  const scheduleMaintenance = () => {
    if (_maintenanceScheduled) return;
    _maintenanceScheduled = true;
    setTimeout(runDomMaintenance, 90);
  };

  const startObserver = () => {
    if (window.__GC_OBS_STARTED__) return;
    const rootTarget = document.documentElement || document;
    if (!rootTarget) return;
    try {
      const mo = new MutationObserver(() => scheduleMaintenance());
      mo.observe(rootTarget, { childList: true, subtree: true, characterData: true });
      window.__GC_OBS_STARTED__ = true;
    } catch (_) {}
  };

  ensureStyle();
  document.addEventListener("DOMContentLoaded", () => {
    startObserver();
    runDomMaintenance();
  }, true);
  startObserver();
  setInterval(() => {
    startObserver();
    runDomMaintenance();
  }, 900);
  runDomMaintenance();
  window.__GC_CHAT_LOCK_INSTALLED__ = true;
})();
"""
        return (
            script.replace("__GC_APP_ID_JSON__", app_id_json)
            .replace("__GC_TR_INIT__", tr_init_json)
            .replace("__GC_DARK_INIT__", dark_init_json)
            .replace("__GC_VOICE_INIT__", voice_init_json)
        )

    def _translate_thoughts_batch_bg(self, entry: dict[str, Any], req_id: str, texts: list[str]) -> None:
        if not texts:
            return
        from .chat_bridge import _instant_hebrew_header, _translate_batch_en_to_he

        results: dict[str, str] = {}
        to_fetch: list[str] = []
        for item in texts[:40]:
            src = str(item or "").strip()
            if not src:
                continue
            with self._tr_lock:
                cached = self._tr_cache.get(src)
            if cached is not None:
                results[src] = cached
                continue
            inst = _instant_hebrew_header(src)
            if inst is not None:
                with self._tr_lock:
                    if len(self._tr_cache) > 3000:
                        self._tr_cache.clear()
                    self._tr_cache[src] = inst
                results[src] = inst
                continue
            to_fetch.append(src)

        failed: list[str] = []
        if to_fetch:
            fetched, failed = _translate_batch_en_to_he(to_fetch)
            with self._tr_lock:
                if len(self._tr_cache) > 3000:
                    self._tr_cache.clear()
                for src, dst in fetched.items():
                    self._tr_cache[src] = dst
                    results[src] = dst

        if not results and not failed:
            return
        wv = entry.get("wv")
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if wv is None or main_native is None or not entry.get("ready"):
            return
        js = f"window.__gcOnThoughtTranslations && window.__gcOnThoughtTranslations({json.dumps(req_id)}, {json.dumps(results, ensure_ascii=False)}, {json.dumps(failed, ensure_ascii=False)});"
        try:
            from System import Action  # type: ignore

            def _push() -> None:
                try:
                    core = getattr(wv, "CoreWebView2", None)
                    if core is not None:
                        core.ExecuteScriptAsync(js)
                except Exception:
                    pass

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_push))
            else:
                _push()
        except Exception:
            pass

    def chat_set_translate_thoughts(self, enabled: bool = True) -> dict[str, Any]:
        flag = bool(enabled)
        self._translate_thoughts_enabled = flag
        js = f"window.__gcSetTranslateThoughts && window.__gcSetTranslateThoughts({json.dumps(flag)});"
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if sys.platform == "win32" and main_native is not None:
            try:
                from System import Action  # type: ignore

                def _apply_all() -> None:
                    with self._chat_lock:
                        entries = list(self._chat_views.values())
                    for ent in entries:
                        try:
                            wv = ent.get("wv")
                            core = getattr(wv, "CoreWebView2", None) if wv is not None and ent.get("ready") else None
                            if core is not None:
                                core.ExecuteScriptAsync(js)
                        except Exception:
                            pass

                if getattr(main_native, "InvokeRequired", False):
                    main_native.BeginInvoke(Action(_apply_all))
                else:
                    _apply_all()
            except Exception:
                pass
        return {"success": True, "enabled": flag}

    def _current_voice_config_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self._voice_hotkey_enabled),
            "key": str(self._voice_hotkey_key or "ctrl_double"),
            "delay_ms": max(500, min(4000, int(self._voice_send_delay_ms or 1500))),
            "global": bool(self._voice_hotkey_global),
        }

    @staticmethod
    def _voice_key_vk_spec(key_spec: str) -> tuple[list[int], bool]:
        ks = str(key_spec or "ctrl_double").strip()
        if ks == "ctrl_double":
            return ([0x11, 0xA2, 0xA3], True)
        if ks == "shift_double":
            return ([0x10, 0xA0, 0xA1], True)
        if ks == "alt_double":
            return ([0x12, 0xA4, 0xA5], True)
        if ks == "capslock_double":
            return ([0x14], False)
        if ks == "f8_double":
            return ([0x77], False)
        if ks == "f9_double":
            return ([0x78], False)
        if ks == "pause_double":
            return ([0x13], False)
        if ks == "enter_double":
            return ([0x0D], False)
        if ks.startswith("code:"):
            code = ks[5:].strip()
            vk_map = {
                "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
                "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
                "Insert": 0x2D, "Delete": 0x2E, "Home": 0x24, "End": 0x23, "PageUp": 0x21, "PageDown": 0x22,
                "Space": 0x20, "Enter": 0x0D, "NumpadEnter": 0x0D, "Tab": 0x09, "Backspace": 0x08,
                "Pause": 0x13, "ScrollLock": 0x91, "CapsLock": 0x14,
                "Backquote": 0xC0, "Escape": 0x1B,
                "Comma": 0xBC, "Period": 0xBE, "Slash": 0xBF, "Semicolon": 0xBA,
                "Quote": 0xDE, "BracketLeft": 0xDB, "BracketRight": 0xDD, "Backslash": 0xDC,
                "Minus": 0xBD, "Equal": 0xBB,
            }
            if code in vk_map:
                return ([vk_map[code]], False)
            if code.startswith("Key") and len(code) == 4 and code[3].isalpha():
                return ([ord(code[3].upper())], False)
            if code.startswith("Digit") and len(code) == 6 and code[5].isdigit():
                return ([ord(code[5])], False)
        return ([], False)

    def _ensure_voice_global_thread(self) -> None:
        if sys.platform != "win32" or self._exiting_done:
            return
        if not (self._voice_hotkey_enabled and self._voice_hotkey_global):
            return
        with self._voice_hook_lock:
            t = self._voice_hook_thread
            if t is not None and t.is_alive():
                return
            self._voice_hook_stop.clear()

            def _monitor() -> None:
                import ctypes
                u32 = ctypes.windll.user32
                skip_vks = {0x15, 0x16, 0x17, 0x18, 0x19, 0x1A, 0xE5, 0xE7, 0xFC, 0xFE}
                scan_vks = [vk for vk in range(0x08, 0xFF) if vk not in skip_vks]
                was_down = False
                down_at = 0.0
                tainted = False
                last_tap_up = 0.0
                last_fire = 0.0
                prev_spec = ""
                other_prev: dict[int, bool] = {vk: ((u32.GetAsyncKeyState(vk) & 0x8000) != 0) for vk in scan_vks}
                while not self._voice_hook_stop.is_set() and not self._exiting_done:
                    if not (self._voice_hotkey_enabled and self._voice_hotkey_global):
                        break
                    cur_spec = str(self._voice_hotkey_key or "ctrl_double")
                    if cur_spec != prev_spec:
                        prev_spec = cur_spec
                        was_down = False
                        tainted = False
                        last_tap_up = 0.0
                    target_vks, is_mod = self._voice_key_vk_spec(cur_spec)
                    if not target_vks:
                        time.sleep(0.2)
                        continue
                    # When Gemini Control itself is foreground (and split browser isn't stealing focus),
                    # JS detectors handle double-tap natively.
                    try:
                        fg = int(u32.GetForegroundWindow() or 0)
                        main_h = int(getattr(self, "_cached_main_hwnd", 0) or 0)
                        if not main_h:
                            main_h = self._main_window_hwnd()
                            if main_h:
                                self._cached_main_hwnd = main_h
                        if fg and main_h and fg == main_h and not (self._split_docked and is_mod):
                            was_down = False
                            last_tap_up = 0.0
                            time.sleep(0.05)
                            continue
                    except Exception:
                        pass
                    now = time.monotonic()
                    down_now = any((u32.GetAsyncKeyState(vk) & 0x8000) != 0 for vk in target_vks)
                    target_set = set(target_vks)
                    any_other_edge = False
                    for vk in scan_vks:
                        if vk in target_set:
                            continue
                        st = (u32.GetAsyncKeyState(vk) & 0x8000) != 0
                        if st and not other_prev.get(vk, False):
                            any_other_edge = True
                        other_prev[vk] = st
                    for mvk in (0x10, 0x11, 0x12, 0x5B, 0x5C):
                        if mvk not in target_set and (u32.GetAsyncKeyState(mvk) & 0x8000) != 0:
                            any_other_edge = True
                    if any_other_edge:
                        if was_down:
                            tainted = True
                        last_tap_up = 0.0
                    if down_now and not was_down:
                        was_down = True
                        down_at = now
                        tainted = any_other_edge
                    elif not down_now and was_down:
                        was_down = False
                        if not tainted and (now - down_at) <= 0.48:
                            if last_tap_up and 0.03 <= (now - last_tap_up) <= 0.60 and (now - last_fire) >= 0.65:
                                last_tap_up = 0.0
                                last_fire = now
                                threading.Thread(
                                    target=self.trigger_voice_dictation,
                                    daemon=True,
                                    name="voice-global-fire",
                                ).start()
                            else:
                                last_tap_up = now
                        else:
                            last_tap_up = 0.0
                    time.sleep(0.02)

            th = threading.Thread(target=_monitor, daemon=True, name="gc-voice-hotkey")
            self._voice_hook_thread = th
            th.start()

    def set_voice_hotkey_config(
        self,
        enabled: bool | None = None,
        key: str | None = None,
        delay_ms: int | None = None,
        global_mode: bool | None = None,
    ) -> dict[str, Any]:
        if enabled is not None:
            self._voice_hotkey_enabled = bool(enabled)
        if key is not None and str(key).strip():
            self._voice_hotkey_key = str(key).strip()[:64]
        if delay_ms is not None:
            self._voice_send_delay_ms = max(500, min(4000, int(delay_ms)))
        if global_mode is not None:
            self._voice_hotkey_global = bool(global_mode)
        if self._voice_hotkey_enabled and self._voice_hotkey_global:
            self._ensure_voice_global_thread()
        cfg = self._current_voice_config_dict()
        js = f"window.__gcSetVoiceHotkeyConfig && window.__gcSetVoiceHotkeyConfig({json.dumps(cfg)});"
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if sys.platform == "win32" and main_native is not None:
            try:
                from System import Action  # type: ignore

                def _apply_all() -> None:
                    with self._chat_lock:
                        entries = list(self._chat_views.values())
                    for ent in entries:
                        try:
                            wv = ent.get("wv")
                            core = getattr(wv, "CoreWebView2", None) if wv is not None and ent.get("ready") else None
                            if core is not None:
                                core.ExecuteScriptAsync(js)
                        except Exception:
                            pass

                if getattr(main_native, "InvokeRequired", False):
                    main_native.BeginInvoke(Action(_apply_all))
                else:
                    _apply_all()
            except Exception:
                pass
        return {"success": True, **cfg}

    def _maybe_show_bg_voice_pill(self, st_v: str, msg_t: str) -> None:
        if sys.platform != "win32" or self._exiting_done:
            return
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if main_native is None or getattr(main_native, "IsDisposed", False):
            return
        try:
            import ctypes
            import ctypes.wintypes as wt
            import math
            from System import Action  # type: ignore
            from System.Drawing import Color, Font, FontStyle, Pen, Rectangle, Region, Size, SolidBrush  # type: ignore
            from System.Drawing.Drawing2D import GraphicsPath, LineCap, LineJoin, SmoothingMode  # type: ignore
            from System.Windows.Forms import ControlStyles, Cursor, Cursors, Form, FormBorderStyle, FormStartPosition, MouseButtons, Screen, TextFormatFlags, TextRenderer, Timer  # type: ignore

            short_map = {
                "started": "אני מקשיב",
                "stopping": "אין בעיה",
                "sent": "אין בעיה",
                "empty": "לא נקלט",
                "no_mic": "אין מיקרופון",
            }
            pill_txt = short_map.get(st_v)
            if not pill_txt:
                return
            if st_v == "started":
                hold_sec = 90.0
            elif st_v == "stopping":
                hold_sec = 4.5
            elif st_v == "sent":
                hold_sec = 1.15
            else:
                hold_sec = 1.35

            def _apply_round_region(form_obj: Any, w_px: int, h_px: int) -> None:
                try:
                    gp = GraphicsPath()
                    r = min(h_px, max(10, h_px - 1))
                    gp.AddArc(0, 0, r, r, 180, 90)
                    gp.AddArc(w_px - r, 0, r, r, 270, 90)
                    gp.AddArc(w_px - r, h_px - r, r, r, 0, 90)
                    gp.AddArc(0, h_px - r, r, r, 90, 90)
                    gp.CloseFigure()
                    form_obj.Region = Region(gp)
                except Exception:
                    pass

            def _hit_send_btn(mx: int, my: int, mm: dict[str, Any]) -> bool:
                if str(mm.get("state") or "") != "started":
                    return False
                br = mm.get("btn_rect")
                if not br:
                    return False
                bx, by, bw, bh = br
                pad = 3
                return (bx - pad) <= mx <= (bx + bw + pad) and (by - pad) <= my <= (by + bh + pad)

            def _show_pill() -> None:
                try:
                    if getattr(main_native, "IsDisposed", False) or self._exiting_done:
                        return
                    u32 = ctypes.WinDLL("user32")
                    u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
                    u32.SetWindowPos.restype = wt.BOOL
                    u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
                    u32.ShowWindow.restype = wt.BOOL
                    u32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
                    u32.GetWindowLongW.restype = ctypes.c_long
                    u32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_long]
                    u32.SetWindowLongW.restype = ctypes.c_long
                    u32.IsWindowVisible.argtypes = [wt.HWND]
                    u32.IsWindowVisible.restype = wt.BOOL
                    hwnd_topmost = wt.HWND(-1)
                    meta = self._voice_pill_meta
                    pf = self._voice_pill_form
                    if pf is None or getattr(pf, "IsDisposed", False):
                        pf = Form()
                        pf.FormBorderStyle = getattr(FormBorderStyle, "None")
                        pf.StartPosition = FormStartPosition.Manual
                        pf.ShowInTaskbar = False
                        pf.TopMost = True
                        pf.Enabled = True
                        pf.Opacity = 0.82
                        pf.BackColor = Color.FromArgb(46, 48, 52)
                        try:
                            from System.Reflection import BindingFlags  # type: ignore
                            prop_db = pf.GetType().GetProperty("DoubleBuffered", BindingFlags.Instance | BindingFlags.NonPublic)
                            if prop_db is not None:
                                prop_db.SetValue(pf, True, None)
                            m_style = pf.GetType().GetMethod("SetStyle", BindingFlags.Instance | BindingFlags.NonPublic)
                            if m_style is not None:
                                m_style.Invoke(pf, [ControlStyles.Selectable, False])
                        except Exception:
                            pass

                        def _on_paint(_s: Any, e: Any) -> None:
                            try:
                                g = e.Graphics
                                g.SmoothingMode = SmoothingMode.AntiAlias
                                cw = int(pf.Width)
                                ch = int(pf.Height)
                                st_cur = str(meta.get("state") or "")
                                txt_cur = str(meta.get("text") or "")
                                scale_p = float(meta.get("scale") or 1.0)
                                bg_brush = SolidBrush(Color.FromArgb(46, 48, 52))
                                try:
                                    g.FillRectangle(bg_brush, 0, 0, cw, ch)
                                finally:
                                    bg_brush.Dispose()
                                try:
                                    gp_b = GraphicsPath()
                                    rr = max(10, ch - 2)
                                    gp_b.AddArc(0, 0, rr, rr, 180, 90)
                                    gp_b.AddArc(cw - rr - 1, 0, rr, rr, 270, 90)
                                    gp_b.AddArc(cw - rr - 1, ch - rr - 1, rr, rr, 0, 90)
                                    gp_b.AddArc(0, ch - rr - 1, rr, rr, 90, 90)
                                    gp_b.CloseFigure()
                                    pen = Pen(Color.FromArgb(132, 138, 146), 1.0)
                                    try:
                                        g.DrawPath(pen, gp_b)
                                    finally:
                                        pen.Dispose()
                                        gp_b.Dispose()
                                except Exception:
                                    pass

                                if st_cur == "started":
                                    br = meta.get("btn_rect")
                                    if br:
                                        bx, by, bw, bh = br
                                        hovered = bool(meta.get("btn_hover"))
                                        circ_col = Color.FromArgb(134, 140, 148) if hovered else Color.FromArgb(92, 96, 102)
                                        cb = SolidBrush(circ_col)
                                        try:
                                            g.FillEllipse(cb, float(bx), float(by), float(bw), float(bh))
                                        finally:
                                            cb.Dispose()
                                        cx = float(bx) + float(bw) / 2.0
                                        cy = float(by) + float(bh) / 2.0
                                        u = float(bw) * 0.23
                                        ap = Pen(Color.FromArgb(248, 250, 252), max(1.5, float(1.7 * scale_p)))
                                        try:
                                            ap.StartCap = LineCap.Round
                                            ap.EndCap = LineCap.Round
                                            ap.LineJoin = LineJoin.Round
                                            g.DrawLine(ap, cx, cy + u, cx, cy - u)
                                            g.DrawLine(ap, cx - u, cy, cx, cy - u)
                                            g.DrawLine(ap, cx + u, cy, cx, cy - u)
                                        finally:
                                            ap.Dispose()

                                    dots_r = float(meta.get("dots_right") or (cw - int(round(10 * scale_p))))
                                    phase_t = time.monotonic() * 5.2
                                    for idx_d in range(3):
                                        p_val = 0.5 + 0.5 * math.sin(phase_t - idx_d * 0.85)
                                        rad = (1.35 + 0.60 * p_val) * scale_p
                                        alpha = int(110 + 145 * p_val)
                                        dcx = dots_r - (2.4 + idx_d * 6.4) * scale_p
                                        dcy = (float(ch) / 2.0) - (0.7 * scale_p * p_val) + (0.35 * scale_p)
                                        db = SolidBrush(Color.FromArgb(alpha, 255, 255, 255))
                                        try:
                                            g.FillEllipse(db, float(dcx - rad), float(dcy - rad), float(rad * 2.0), float(rad * 2.0))
                                        finally:
                                            db.Dispose()

                                fnt = Font("Segoe UI", 9.5, FontStyle.Bold)
                                try:
                                    flags = TextFormatFlags.RightToLeft | TextFormatFlags.VerticalCenter | TextFormatFlags.HorizontalCenter | TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix
                                    tr_tuple = meta.get("txt_rect")
                                    if tr_tuple:
                                        txt_rect = Rectangle(int(tr_tuple[0]), int(tr_tuple[1]), max(20, int(tr_tuple[2])), int(tr_tuple[3]))
                                    else:
                                        txt_rect = Rectangle(int(round(8 * scale_p)), 0, max(20, cw - int(round(16 * scale_p))), ch)
                                    txt_col = Color.FromArgb(250, 250, 252) if st_cur == "started" else (Color.FromArgb(236, 253, 245) if st_cur in ("stopping", "sent") else Color.FromArgb(253, 230, 138))
                                    TextRenderer.DrawText(g, txt_cur, fnt, txt_rect, txt_col, flags)
                                finally:
                                    fnt.Dispose()
                            except Exception:
                                pass

                        def _on_mouse_move(_s: Any, e: Any) -> None:
                            try:
                                over = _hit_send_btn(int(e.X), int(e.Y), meta)
                                if over != bool(meta.get("btn_hover")):
                                    meta["btn_hover"] = over
                                    pf.Cursor = Cursors.Hand if over else Cursors.Default
                                    pf.Opacity = 0.90 if over else 0.82
                                    pf.Invalidate()
                            except Exception:
                                pass

                        def _on_mouse_leave(_s: Any, _e: Any) -> None:
                            try:
                                if bool(meta.get("btn_hover")):
                                    meta["btn_hover"] = False
                                    pf.Cursor = Cursors.Default
                                    pf.Opacity = 0.82
                                    pf.Invalidate()
                            except Exception:
                                pass

                        def _on_mouse_down(_s: Any, e: Any) -> None:
                            try:
                                if e.Button != MouseButtons.Left:
                                    return
                                if not _hit_send_btn(int(e.X), int(e.Y), meta):
                                    return
                                now_c = time.monotonic()
                                if (now_c - float(meta.get("last_click") or 0.0)) < 0.45:
                                    return
                                meta["last_click"] = now_c
                                meta["btn_hover"] = False
                                pf.Cursor = Cursors.Default
                                pf.Opacity = 0.82
                                threading.Thread(
                                    target=lambda: self.trigger_voice_dictation(bypass_debounce=True),
                                    daemon=True,
                                    name="voice-pill-send",
                                ).start()
                            except Exception:
                                pass

                        pf.Paint += _on_paint
                        pf.MouseMove += _on_mouse_move
                        pf.MouseLeave += _on_mouse_leave
                        pf.MouseDown += _on_mouse_down
                        _ = pf.Handle
                        self._voice_pill_form = pf
                        self._voice_pill_label = None

                    try:
                        dpi = float(getattr(pf, "DeviceDpi", 96) or 96)
                    except Exception:
                        dpi = 96.0
                    scale = max(0.85, min(2.0, dpi / 96.0))
                    fnt_m = Font("Segoe UI", 9.5, FontStyle.Bold)
                    try:
                        measured = TextRenderer.MeasureText(pill_txt, fnt_m)
                        tw = int(measured.Width)
                    except Exception:
                        tw = int(len(pill_txt) * 8.0 * scale)
                    finally:
                        fnt_m.Dispose()
                    h = max(28, int(round(32 * scale)))
                    if st_v == "started":
                        pad_l = int(round(6 * scale))
                        btn_d = max(18, int(round(21 * scale)))
                        gap1 = int(round(6 * scale))
                        gap2 = int(round(5 * scale))
                        dots_w = int(round(19 * scale))
                        pad_r = int(round(10 * scale))
                        w = max(int(round(128 * scale)), pad_l + btn_d + gap1 + tw + gap2 + dots_w + pad_r)
                        meta["btn_rect"] = (pad_l, (h - btn_d) // 2, btn_d, btn_d)
                        meta["dots_right"] = w - pad_r
                        meta["txt_rect"] = (pad_l + btn_d + gap1 - int(round(1 * scale)), 0, tw + int(round(6 * scale)), h)
                    else:
                        w = max(int(round(88 * scale)), tw + int(round(30 * scale)))
                        meta["btn_rect"] = None
                        meta["btn_hover"] = False
                        meta["dots_right"] = 0
                        meta["txt_rect"] = (int(round(10 * scale)), 0, w - int(round(20 * scale)), h)
                        try:
                            pf.Cursor = Cursors.Default
                            pf.Opacity = 0.82
                        except Exception:
                            pass
                    try:
                        wa = Screen.FromPoint(Cursor.Position).WorkingArea
                    except Exception:
                        wa = Screen.PrimaryScreen.WorkingArea
                    x = int(wa.X + (wa.Width - w) // 2)
                    target_y = int(wa.Y + int(round(8 * scale)))
                    hide_y = int(wa.Y - h - 6)
                    ph = int(pf.Handle.ToInt64())
                    was_hidden = (meta.get("phase") == "hidden") or not bool(u32.IsWindowVisible(wt.HWND(ph)))
                    meta["state"] = st_v
                    meta["text"] = pill_txt
                    meta["scale"] = scale
                    meta["w"] = w
                    meta["h"] = h
                    meta["x"] = x
                    meta["target_y"] = target_y
                    meta["hide_y"] = hide_y
                    now_m = time.monotonic()
                    meta["hold_until"] = now_m + hold_sec
                    pf.Size = Size(w, h)
                    _apply_round_region(pf, w, h)
                    ex = int(u32.GetWindowLongW(wt.HWND(ph), -20) or 0)
                    u32.SetWindowLongW(wt.HWND(ph), -20, (ex & ~0x00000020) | 0x08000000 | 0x00000080 | 0x00000008)
                    if was_hidden:
                        meta["cur_y"] = float(hide_y)
                        meta["phase"] = "entering"
                        meta["anim_start"] = now_m
                        u32.SetWindowPos(wt.HWND(ph), hwnd_topmost, x, hide_y, w, h, 0x0010 | 0x0040)
                    else:
                        cy = int(round(float(meta.get("cur_y", target_y))))
                        if meta.get("phase") == "exiting":
                            meta["phase"] = "entering"
                            meta["anim_start"] = now_m
                        u32.SetWindowPos(wt.HWND(ph), hwnd_topmost, x, cy, w, h, 0x0010 | 0x0040)
                    pf.Invalidate()
                    pf.Update()

                    tm = self._voice_pill_timer
                    if tm is None:
                        tm = Timer()
                        tm.Interval = 16

                        def _on_tick(_s: Any = None, _e: Any = None) -> None:
                            try:
                                p = self._voice_pill_form
                                if p is None or getattr(p, "IsDisposed", False) or self._exiting_done:
                                    tm.Stop()
                                    return
                                mm = self._voice_pill_meta
                                phase = str(mm.get("phase") or "hidden")
                                now_t = time.monotonic()
                                ph_t = int(p.Handle.ToInt64())
                                px = int(mm.get("x") or 0)
                                pw = int(mm.get("w") or 132)
                                ph_h = int(mm.get("h") or 32)
                                ty = float(mm.get("target_y") or 6)
                                hy = float(mm.get("hide_y") or -40)
                                if phase == "entering":
                                    dur = 0.17
                                    prog = min(1.0, max(0.0, (now_t - float(mm.get("anim_start") or now_t)) / dur))
                                    eased = 1.0 - (1.0 - prog) ** 3
                                    cy = hy + (ty - hy) * eased
                                    mm["cur_y"] = cy
                                    u32.SetWindowPos(wt.HWND(ph_t), hwnd_topmost, px, int(round(cy)), pw, ph_h, 0x0010 | 0x0001 | 0x0040)
                                    if str(mm.get("state") or "") == "started":
                                        dt = int(mm.get("dot_tick") or 0) + 1
                                        mm["dot_tick"] = dt
                                        if dt % 2 == 0:
                                            p.Invalidate()
                                    if prog >= 1.0:
                                        mm["phase"] = "visible"
                                elif phase == "visible":
                                    if str(mm.get("state") or "") == "started":
                                        dt = int(mm.get("dot_tick") or 0) + 1
                                        mm["dot_tick"] = dt
                                        if dt % 2 == 0:
                                            p.Invalidate()
                                    if now_t >= float(mm.get("hold_until") or 0.0):
                                        mm["phase"] = "exiting"
                                        mm["anim_start"] = now_t
                                elif phase == "exiting":
                                    dur = 0.16
                                    prog = min(1.0, max(0.0, (now_t - float(mm.get("anim_start") or now_t)) / dur))
                                    eased = prog ** 2
                                    cy = ty + (hy - ty) * eased
                                    mm["cur_y"] = cy
                                    u32.SetWindowPos(wt.HWND(ph_t), hwnd_topmost, px, int(round(cy)), pw, ph_h, 0x0010 | 0x0001 | 0x0040)
                                    if prog >= 1.0:
                                        mm["phase"] = "hidden"
                                        u32.ShowWindow(wt.HWND(ph_t), 0)
                                        tm.Stop()
                                else:
                                    tm.Stop()
                            except Exception:
                                try:
                                    tm.Stop()
                                except Exception:
                                    pass

                        tm.Tick += _on_tick
                        self._voice_pill_timer = tm
                    if not tm.Enabled:
                        tm.Start()
                except Exception:
                    pass

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_show_pill))
            else:
                _show_pill()
        except Exception:
            pass

    def trigger_voice_dictation(self, bypass_debounce: bool = False) -> dict[str, Any]:
        if not self._voice_hotkey_enabled:
            return {"success": False, "disabled": True}
        now = time.monotonic()
        with self._voice_trigger_lock:
            if not bypass_debounce and (now - self._voice_last_trigger_ts) < 0.65:
                return {"success": True, "debounced": True}
            self._voice_last_trigger_ts = now
        delay_ms = max(500, min(4000, int(self._voice_send_delay_ms or 1500)))
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if sys.platform != "win32" or main_native is None:
            return {"success": False, "error": "חלון האפליקציה אינו זמין"}
        with self._chat_lock:
            acc_id = self._chat_active_account_id
            if not acc_id and self._runtime is not None:
                acc_id = str(getattr(self._runtime.accounts, "active_account_id", "") or "")
            entry = self._chat_views.get(acc_id) if acc_id else None
            if entry is None and self._chat_views:
                entry = next(iter(self._chat_views.values()), None)
        if not entry or not entry.get("ready"):
            self._eval_main_js_async(f"showToast({json.dumps('חלון הצ׳אט עדיין נטען...')});")
            return {"success": False, "error": "חלון הצ׳אט עדיין נטען"}
        wv = entry.get("wv")
        if wv is None:
            return {"success": False, "error": "WebView2 לא זמין"}
        try:
            from System import Action  # type: ignore
            js = f"window.__gcTriggerVoiceDictation && window.__gcTriggerVoiceDictation({int(delay_ms)});"
            def _exec_voice() -> None:
                try:
                    if getattr(main_native, "IsDisposed", False) or getattr(wv, "IsDisposed", False):
                        return
                    try:
                        if int(getattr(wv, "Width", 0) or 0) < 140 or int(getattr(wv, "Height", 0) or 0) < 140:
                            from System.Drawing import Size  # type: ignore
                            wv.Size = Size(900, 700)
                    except Exception:
                        pass
                    core = getattr(wv, "CoreWebView2", None)
                    if core is not None:
                        try:
                            if getattr(core, "IsSuspended", False):
                                core.Resume()
                        except Exception:
                            pass
                        try:
                            from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel  # type: ignore
                            core.MemoryUsageTargetLevel = CoreWebView2MemoryUsageTargetLevel.Normal
                        except Exception:
                            pass
                        core.ExecuteScriptAsync(js)
                except Exception:
                    pass
            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_exec_voice))
            else:
                _exec_voice()
            return {"success": True, "delay_ms": delay_ms}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def set_ui_theme(self, dark: bool = False) -> dict[str, Any]:
        flag = bool(dark)
        self._dark_theme = flag
        if sys.platform != "win32" or self._window is None:
            return {"success": True, "dark": flag}
        main_native = getattr(self._window, "native", None)
        if main_native is None or getattr(main_native, "IsDisposed", False):
            return {"success": True, "dark": flag}
        js = f"window.__gcSetChatTheme && window.__gcSetChatTheme({json.dumps(flag)});"
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2PreferredColorScheme  # type: ignore
            from System import Action  # type: ignore
            from System.Drawing import Color  # type: ignore

            scheme = CoreWebView2PreferredColorScheme.Dark if flag else CoreWebView2PreferredColorScheme.Light
            bg = Color.FromArgb(32, 33, 36) if flag else Color.White

            def _apply_theme() -> None:
                try:
                    from System.Drawing import ColorTranslator  # type: ignore
                    rim_hex = "#18181B" if flag else "#F4F4F5"
                    main_native.BackColor = ColorTranslator.FromHtml(rim_hex)
                except Exception:
                    pass
                with self._chat_lock:
                    entries = list(self._chat_views.values())
                for ent in entries:
                    wv = ent.get("wv")
                    if wv is None:
                        continue
                    try:
                        wv.DefaultBackgroundColor = bg
                    except Exception:
                        pass
                    try:
                        core = getattr(wv, "CoreWebView2", None)
                        if core is not None:
                            try:
                                core.Profile.PreferredColorScheme = scheme
                            except Exception:
                                pass
                            if ent.get("ready"):
                                core.ExecuteScriptAsync(js)
                    except Exception:
                        pass

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_apply_theme))
            else:
                _apply_theme()
        except Exception:
            pass
        return {"success": True, "dark": flag}

    def _install_frameless_resize_hook_ui(self, native: Any) -> bool:
        # Intentionally disabled: subclassing live BrowserForm GWLP_WNDPROC in Python
        # causes cross-process WebView2 hangs (AppHangXProcB1). Resizing uses non-blocking
        # SetWindowPos drag loop + WinForms Padding(5) rim instead.
        return False

    def start_window_resize(self, edge: str = "") -> dict[str, Any]:
        if sys.platform != "win32" or self._window is None or self._is_onboarding_mode:
            return {"success": False}
        edge_clean = str(edge or "").strip().lower()
        valid_edges = {"left", "right", "top", "bottom", "top-left", "top-right", "bottom-left", "bottom-right"}
        if edge_clean not in valid_edges:
            return {"success": False}

        with self._resize_lock:
            if self._resize_active:
                return {"success": True, "already_active": True}
            self._resize_active = True

        try:
            import ctypes
            import ctypes.wintypes as wt

            native = getattr(self._window, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                with self._resize_lock:
                    self._resize_active = False
                return {"success": False}

            u32 = ctypes.windll.user32
            hwnd = int(native.Handle.ToInt64())
            if hwnd <= 0 or u32.IsZoomed(hwnd):
                with self._resize_lock:
                    self._resize_active = False
                return {"success": False}

            scale = float(getattr(native, "_scale", 1.0) or 1.0)
            if scale < 0.5 or scale > 4.0:
                scale = 1.0
            min_w = max(340, int(round(340 * scale)))
            min_h = max(300, int(round(300 * scale)))

            pt0 = wt.POINT()
            rc0 = wt.RECT()
            u32.GetCursorPos(ctypes.byref(pt0))
            u32.GetWindowRect(hwnd, ctypes.byref(rc0))
            start_x, start_y = int(pt0.x), int(pt0.y)
            orig_l, orig_t, orig_r, orig_b = int(rc0.left), int(rc0.top), int(rc0.right), int(rc0.bottom)
            vk_primary = 0x02 if u32.GetSystemMetrics(23) else 0x01
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010

            resize_l = "left" in edge_clean
            resize_r = "right" in edge_clean
            resize_t = "top" in edge_clean
            resize_b = "bottom" in edge_clean

            def _drag_loop() -> None:
                pt = wt.POINT()
                last_rect = (orig_l, orig_t, orig_r - orig_l, orig_b - orig_t)
                started_at = time.monotonic()
                try:
                    u32.ReleaseCapture()
                    while not self._force_exit:
                        elapsed = time.monotonic() - started_at
                        btn_down = (u32.GetAsyncKeyState(vk_primary) & 0x8000) != 0
                        if not btn_down and elapsed >= 0.14:
                            break
                        if elapsed > 30.0:
                            break
                        if not u32.IsWindow(hwnd) or u32.IsZoomed(hwnd):
                            break
                        u32.GetCursorPos(ctypes.byref(pt))
                        dx = int(pt.x) - start_x
                        dy = int(pt.y) - start_y
                        nl, nt, nr, nb = orig_l, orig_t, orig_r, orig_b
                        if resize_l:
                            nl = min(orig_r - min_w, orig_l + dx)
                        if resize_r:
                            nr = max(orig_l + min_w, orig_r + dx)
                        if resize_t:
                            nt = min(orig_b - min_h, orig_t + dy)
                        if resize_b:
                            nb = max(orig_t + min_h, orig_b + dy)
                        nw = max(min_w, nr - nl)
                        nh = max(min_h, nb - nt)
                        cur_rect = (nl, nt, nw, nh)
                        if cur_rect != last_rect:
                            u32.SetWindowPos(hwnd, 0, nl, nt, nw, nh, SWP_NOZORDER | SWP_NOACTIVATE)
                            last_rect = cur_rect
                        time.sleep(0.01)
                except Exception as exc:
                    self._log_ui(f"window resize drag loop error: {exc}")
                finally:
                    with self._resize_lock:
                        self._resize_active = False
                    try:
                        self._sync_chat_bounds()
                        if self._split_docked:
                            self._sync_split_bounds()
                    except Exception:
                        pass
                    self._eval_main_js_async(
                        "window.syncDockedChatRect && window.syncDockedChatRect(true);"
                    )

            threading.Thread(target=_drag_loop, daemon=True, name="win-resize-drag").start()
            return {"success": True}
        except Exception as exc:
            with self._resize_lock:
                self._resize_active = False
            self._log_ui(f"start_window_resize error: {exc}")
            return {"success": False, "error": str(exc)}

    def _reset_chat_view_on_logout(self, account_ids: list[str]) -> None:
        if sys.platform != "win32" or self._window is None:
            return
        main_native = getattr(self._window, "native", None)
        if main_native is None:
            return
        login_url = "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Faistudio.google.com%2F"
        def _do() -> None:
            with self._chat_lock:
                targets = [self._chat_views.get(aid) for aid in account_ids if aid in self._chat_views]
            for ent in targets:
                if not ent:
                    continue
                wv = ent.get("wv")
                core = getattr(wv, "CoreWebView2", None) if wv is not None else None
                if core is not None:
                    try:
                        core.CookieManager.DeleteAllCookies()
                    except Exception:
                        pass
                    try:
                        core.Navigate(login_url)
                    except Exception:
                        pass
        try:
            from System import Action  # type: ignore
            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_do))
            else:
                _do()
        except Exception:
            pass

    def _get_or_create_chat_entry_ui(self, main_native: Any, acc_id: str, prof_dir: str, initial_url: str) -> dict[str, Any]:
        with self._chat_lock:
            existing = self._chat_views.get(acc_id)
            if existing is not None:
                return existing

        from Microsoft.Web.WebView2.Core import (  # type: ignore
            CoreWebView2PermissionKind,
            CoreWebView2PermissionState,
        )
        from Microsoft.Web.WebView2.WinForms import (  # type: ignore
            CoreWebView2CreationProperties,
            WebView2,
        )
        from System.Drawing import Color  # type: ignore
        from System.Windows.Forms import DockStyle  # type: ignore

        start_url = self._resolve_chat_studio_url(acc_id, initial_url)
        entry: dict[str, Any] = {
            "wv": None,
            "ready": False,
            "page_ready": False,
            "nav_failed": False,
            "stalled_hidden": False,
            "load_started_at": time.time(),
            "error": "",
            "url": start_url,
            "allowed_url": start_url,
            "pending_url": start_url,
            "title": "",
            "last_login_sync_ts": 0.0,
            "_retried_isolated": False,
        }

        def _create_wv(target_prof: str) -> Any:
            ctrl = WebView2()
            shared_env = self._resolve_shared_wv2_env_ui(main_native, target_prof)
            if shared_env is None:
                ctrl.CreationProperties = self._build_webview2_creation_props(target_prof)
            ctrl.Dock = getattr(DockStyle, "None")
            ctrl.DefaultBackgroundColor = Color.FromArgb(32, 33, 36) if self._dark_theme else Color.White
            ctrl.Visible = False
            main_native.Controls.Add(ctrl)
            return ctrl

        def _sync_meta() -> None:
            try:
                cur_wv = entry.get("wv")
                if cur_wv is None:
                    return
                src = str(cur_wv.Source.ToString()) if cur_wv.Source is not None else ""
                if src and src != "about:blank":
                    entry["url"] = src
                core = getattr(cur_wv, "CoreWebView2", None)
                if core is not None:
                    entry["title"] = str(getattr(core, "DocumentTitle", "") or "")
            except Exception:
                pass

        def _attach_and_init(ctrl: Any, target_prof_dir: str) -> None:
            prof_key = _normalize_profile_dir_str(target_prof_dir) or "__default__"
            entry["prof_dir"] = prof_key
            init_done = {"v": False}

            def _on_init_completed(sender: Any, args: Any) -> None:
                if not init_done["v"]:
                    init_done["v"] = True
                    self._finish_wv2_init_ui(prof_key)
                try:
                    if not getattr(args, "IsSuccess", False):
                        init_exc = getattr(args, "InitializationException", None)
                        self._log_ui(f"chat WebView2 init failed ({acc_id}): {init_exc}")
                        if not entry.get("_retried_isolated"):
                            entry["_retried_isolated"] = True
                            try:
                                bounds = ctrl.Bounds
                                was_vis = bool(getattr(ctrl, "Visible", False))
                                main_native.Controls.Remove(ctrl)
                                ctrl.Dispose()
                            except Exception:
                                bounds = None
                                was_vis = False
                            if prof_dir:
                                p_prof = Path(prof_dir)
                                if p_prof.name == "webview_profile":
                                    fallback_dir = str((p_prof.parent / "webview_profiles" / f"_chat_{acc_id}").resolve())
                                else:
                                    fallback_dir = str((p_prof.parent / f"_chat_{acc_id}").resolve())
                            else:
                                fallback_dir = ""
                            new_ctrl = _create_wv(fallback_dir)
                            if bounds is not None:
                                new_ctrl.Bounds = bounds
                            new_ctrl.Visible = was_vis
                            if was_vis:
                                try:
                                    main_native.Controls.SetChildIndex(new_ctrl, 0)
                                    new_ctrl.BringToFront()
                                except Exception:
                                    pass
                            entry["wv"] = new_ctrl
                            _attach_and_init(new_ctrl, fallback_dir)
                        else:
                            entry["error"] = str(init_exc or "WebView2 initialization failed")
                        return

                    entry["error"] = ""
                    entry["ready"] = True
                    core = getattr(ctrl, "CoreWebView2", None)
                    if core is not None:
                        try:
                            core.Settings.AreDefaultContextMenusEnabled = True
                            core.Settings.AreBrowserAcceleratorKeysEnabled = True
                            core.Settings.AreDevToolsEnabled = False
                            core.Settings.IsStatusBarEnabled = False
                            core.Settings.IsZoomControlEnabled = False
                            core.Settings.IsSwipeNavigationEnabled = False
                            core.Settings.IsWebMessageEnabled = True
                        except Exception:
                            pass
                        try:
                            from Microsoft.Web.WebView2.Core import CoreWebView2PreferredColorScheme  # type: ignore

                            core.Profile.PreferredColorScheme = (
                                CoreWebView2PreferredColorScheme.Dark
                                if self._dark_theme
                                else CoreWebView2PreferredColorScheme.Light
                            )
                        except Exception:
                            pass

                        def _on_perm(_s: Any, pargs: Any) -> None:
                            try:
                                clip_kind = getattr(CoreWebView2PermissionKind, "ClipboardRead", None)
                                if pargs.PermissionKind == CoreWebView2PermissionKind.Microphone or (
                                    clip_kind is not None and pargs.PermissionKind == clip_kind
                                ):
                                    pargs.State = CoreWebView2PermissionState.Allow
                                    pargs.Handled = True
                            except Exception:
                                pass

                        def _on_new_win(_s: Any, nargs: Any) -> None:
                            try:
                                nargs.Handled = True
                            except Exception:
                                pass

                        def _on_nav_starting(_s: Any, nargs: Any) -> None:
                            try:
                                target_uri = str(getattr(nargs, "Uri", "") or "").strip()
                                allowed_u = str(entry.get("allowed_url") or "")
                                if target_uri and not self._is_allowed_chat_url(target_uri, allowed_u):
                                    nargs.Cancel = True
                                    return
                                if target_uri and target_uri != "about:blank":
                                    entry["load_started_at"] = time.time()
                                    entry["page_ready"] = False
                                    entry["nav_failed"] = False
                                    entry["error"] = ""
                                    if entry.get("stalled_hidden"):
                                        entry["stalled_hidden"] = False
                                        self._sync_chat_bounds()
                            except Exception:
                                pass
                        def _on_src_changed(_s: Any, _a: Any) -> None:
                            _sync_meta()

                        def _on_web_msg(_s: Any, wargs: Any) -> None:
                            try:
                                raw_msg = ""
                                try:
                                    raw_msg = str(wargs.TryGetWebMessageAsString() or "")
                                except Exception:
                                    raw_msg = ""
                                if not raw_msg:
                                    try:
                                        wm_json = str(getattr(wargs, "WebMessageAsJson", "") or "")
                                        if wm_json:
                                            parsed_outer = json.loads(wm_json)
                                            raw_msg = parsed_outer if isinstance(parsed_outer, str) else wm_json
                                    except Exception:
                                        raw_msg = ""
                                if not raw_msg:
                                    return
                                data = json.loads(raw_msg) if isinstance(raw_msg, str) else raw_msg
                                if isinstance(data, dict) and data.get("type") == "gc_chat_loaded":
                                    entry["page_ready"] = True
                                    entry["nav_failed"] = False
                                    entry["error"] = ""
                                    if entry.get("stalled_hidden"):
                                        entry["stalled_hidden"] = False
                                        self._sync_chat_bounds()
                                    return
                                if isinstance(data, dict) and data.get("type") == "gc_voice_hotkey":
                                    threading.Thread(
                                        target=self.trigger_voice_dictation,
                                        daemon=True,
                                        name="voice-hotkey",
                                    ).start()
                                    return
                                if isinstance(data, dict) and data.get("type") == "gc_voice_status":
                                    st_v = str(data.get("state") or "")
                                    d_sec = round(max(500, int(data.get("delay_ms") or self._voice_send_delay_ms or 1500)) / 1000.0, 1)
                                    sec_txt = str(int(d_sec)) if float(d_sec).is_integer() else str(d_sec)
                                    msg_map = {
                                        "started": "ההקלטה הקולית התחילה — לחץ פעמיים שוב לסיום ושליחה",
                                        "stopping": f"ההקלטה הסתיימה — ממתין {sec_txt} שנ׳ ושולח...",
                                        "sent": "ההודעה הקולית נשלחה",
                                        "empty": "לא נקלט טקסט בהקלטה לשליחה",
                                        "no_mic": "כפתור המיקרופון לא נמצא בחלון הצ׳אט",
                                    }
                                    msg_t = msg_map.get(st_v)
                                    if msg_t:
                                        self._eval_main_js_async(f"showToast({json.dumps(msg_t)});")
                                        self._maybe_show_bg_voice_pill(st_v, msg_t)
                                    return
                                if isinstance(data, dict) and data.get("type") == "gc_translate_thoughts":
                                    rid = str(data.get("reqId") or "")
                                    texts = data.get("texts") or []
                                    if isinstance(texts, list) and texts and self._translate_thoughts_enabled:
                                        threading.Thread(
                                            target=self._translate_thoughts_batch_bg,
                                            args=(entry, rid, [str(t) for t in texts]),
                                            daemon=True,
                                        ).start()
                            except Exception:
                                pass

                        core.PermissionRequested += _on_perm
                        core.NewWindowRequested += _on_new_win
                        core.NavigationStarting += _on_nav_starting
                        core.SourceChanged += _on_src_changed
                        core.WebMessageReceived += _on_web_msg

                        try:
                            lock_js = self._build_chat_lock_script(
                                entry.get("allowed_url") or start_url,
                                translate_thoughts=self._translate_thoughts_enabled,
                                dark_theme=self._dark_theme,
                                voice_config=self._current_voice_config_dict(),
                            )
                            core.AddScriptToExecuteOnDocumentCreatedAsync(lock_js)
                        except Exception:
                            pass

                    target = str(entry.get("pending_url") or start_url).strip()
                    entry["pending_url"] = ""
                    if core is not None and target:
                        core.Navigate(target)
                except Exception as exc:
                    self._log_ui(f"chat _on_init_completed error ({acc_id}): {exc}")

            def _on_nav_completed(sender: Any, args: Any) -> None:
                _sync_meta()
                try:
                    is_ok = True
                    try:
                        is_ok = bool(getattr(args, "IsSuccess", True))
                    except Exception:
                        is_ok = True
                    if not is_ok:
                        err_st = ""
                        try:
                            err_st = str(getattr(args, "WebErrorStatus", "") or "")
                        except Exception:
                            err_st = ""
                        entry["page_ready"] = False
                        entry["nav_failed"] = True
                        entry["error"] = f"טעינת העמוד נכשלה ({err_st})" if err_st else "טעינת העמוד נכשלה"
                        return
                    core = getattr(ctrl, "CoreWebView2", None)
                    cur_u = str(entry.get("url") or "").lower()
                    if core is not None:
                        allowed_app = self._extract_app_id(str(entry.get("allowed_url") or ""))
                        try:
                            core.ExecuteScriptAsync(f"window.__GC_ALLOWED_APP_ID__ = {json.dumps(allowed_app)};")
                            core.ExecuteScriptAsync(
                                self._build_chat_lock_script(
                                    str(entry.get("allowed_url") or ""),
                                    translate_thoughts=self._translate_thoughts_enabled,
                                    dark_theme=self._dark_theme,
                                    voice_config=self._current_voice_config_dict(),
                                )
                            )
                        except Exception:
                            pass
                    if "aistudio.google.com" in cur_u and self._runtime is not None:
                        now = time.time()
                        if (now - float(entry.get("last_login_sync_ts") or 0.0)) > 5.0:
                            entry["last_login_sync_ts"] = now
                            def _refresh_bridge() -> None:
                                try:
                                    br = self._runtime.accounts.get_bridge(acc_id, ensure_window=False)
                                    if br is not None and br.status == "needs_login" and br._window is not None:
                                        br.navigate(br.studio_url)
                                except Exception:
                                    pass
                            threading.Thread(target=_refresh_bridge, daemon=True).start()
                except Exception:
                    pass

            ctrl.CoreWebView2InitializationCompleted += _on_init_completed
            ctrl.NavigationCompleted += _on_nav_completed

            def _start_init() -> None:
                if getattr(ctrl, "IsDisposed", False):
                    if not init_done["v"]:
                        init_done["v"] = True
                        self._finish_wv2_init_ui(prof_key)
                    return
                shared_env = self._resolve_shared_wv2_env_ui(main_native, target_prof_dir)
                ctrl.EnsureCoreWebView2Async(shared_env)

            self._enqueue_wv2_init_ui(prof_key, _start_init)

        wv = _create_wv(prof_dir)
        entry["wv"] = wv
        _attach_and_init(wv, prof_dir)

        with self._chat_lock:
            self._chat_views[acc_id] = entry
        return entry

    def _sync_chat_bounds(self, nav_url: str = "", force_nav: bool = False) -> None:
        if sys.platform != "win32":
            return
        main_win = self._window
        if main_win is None:
            return
        main_native = getattr(main_win, "native", None)
        main_browser = getattr(main_native, "browser", None) if main_native is not None else None
        main_wv = getattr(main_browser, "webview", None) if main_browser is not None else None
        if main_native is None or main_wv is None:
            return

        if nav_url:
            with self._chat_lock:
                self._chat_pending_nav_url = str(nav_url).strip()

        try:
            from System import Action  # type: ignore
            from System.Drawing import Rectangle  # type: ignore

            def _apply() -> None:
                try:
                    with self._chat_lock:
                        docked = self._chat_docked
                        rect = self._chat_rect
                        acc_id = self._chat_active_account_id
                        pending_nav = self._chat_pending_nav_url
                        self._chat_pending_nav_url = ""
                        need_hook = not self._chat_hooked
                        if need_hook:
                            self._chat_hooked = True
                    if need_hook:
                        try:
                            def _on_resize(_s: Any, _a: Any) -> None:
                                if self._chat_docked and not self._chat_bounds_pending:
                                    self._chat_bounds_pending = True
                                    def _deferred_chat() -> None:
                                        self._chat_bounds_pending = False
                                        self._sync_chat_bounds()
                                    try:
                                        main_native.BeginInvoke(Action(_deferred_chat))
                                    except Exception:
                                        self._chat_bounds_pending = False
                            main_native.SizeChanged += _on_resize
                        except Exception:
                            pass

                    if not docked or rect is None or not acc_id:
                        with self._chat_lock:
                            entries = list(self._chat_views.values())
                        for ent in entries:
                            wv = ent.get("wv")
                            if wv is not None and getattr(wv, "Visible", False):
                                wv.Visible = False
                        return

                    if main_native.WindowState.ToString() == "Minimized":
                        return
                    rx, ry, rw, rh, vw, vh = rect
                    if vw <= 0 or vh <= 0 or rw <= 20 or rh <= 20:
                        return
                    mw = max(1, int(main_wv.Width))
                    mh = max(1, int(main_wv.Height))
                    loc = main_wv.Location
                    lx = int(loc.X + round((rx / vw) * mw))
                    ly = int(loc.Y + round((ry / vh) * mh))
                    lw = max(140, int(round((rw / vw) * mw)))
                    lh = max(140, int(round((rh / vh) * mh)))

                    _aid, prof_dir = self._resolve_split_account(acc_id)
                    target_entry = self._get_or_create_chat_entry_ui(main_native, acc_id, prof_dir, pending_nav)

                    with self._chat_lock:
                        items = list(self._chat_views.items())
                    for oid, ent in items:
                        owv = ent.get("wv")
                        if owv is None:
                            continue
                        if oid != acc_id and getattr(owv, "Visible", False):
                            owv.Visible = False

                    wv = target_entry["wv"]
                    new_bounds = Rectangle(lx, ly, lw, lh)
                    if wv.Bounds != new_bounds:
                        wv.Bounds = new_bounds
                    if target_entry.get("stalled_hidden"):
                        if wv.Visible:
                            wv.Visible = False
                    elif not wv.Visible:
                        wv.Visible = True
                        try:
                            main_native.Controls.SetChildIndex(wv, 0)
                        except Exception:
                            pass
                        wv.BringToFront()

                    if pending_nav:
                        clean_u = self._resolve_chat_studio_url(acc_id, pending_nav)
                        cur = str(wv.Source.ToString()) if wv.Source is not None else str(target_entry.get("url") or "")
                        cur_app = self._extract_app_id(cur)
                        new_app = self._extract_app_id(clean_u)
                        need_nav = force_nav or (new_app and cur_app != new_app) or (not new_app and cur.rstrip("/") != clean_u.rstrip("/"))
                        if "accounts.google" in cur.lower() and not force_nav:
                            need_nav = False
                        if need_nav:
                            target_entry["allowed_url"] = clean_u
                            target_entry["url"] = clean_u
                            target_entry["load_started_at"] = time.time()
                            target_entry["page_ready"] = False
                            target_entry["nav_failed"] = False
                            target_entry["stalled_hidden"] = False
                            target_entry["error"] = ""
                            if not wv.Visible:
                                wv.Visible = True
                                try:
                                    main_native.Controls.SetChildIndex(wv, 0)
                                except Exception:
                                    pass
                                wv.BringToFront()
                            if target_entry.get("ready") and getattr(wv, "CoreWebView2", None) is not None:
                                wv.CoreWebView2.Navigate(clean_u)
                            else:
                                target_entry["pending_url"] = clean_u
                except Exception as exc:
                    self._log_ui(f"chat _sync_chat_bounds error: {exc}")

            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_apply))
            else:
                _apply()
        except Exception as exc:
            self._log_ui(f"chat _sync_chat_bounds dispatch error: {exc}")

    def chat_dock_view(
        self,
        docked: bool = False,
        rx: float = 0,
        ry: float = 0,
        rw: float = 0,
        rh: float = 0,
        vw: float = 1,
        vh: float = 1,
        account_id: str = "",
        url: str = "",
    ) -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "שרת הצ׳אט לא מחובר מקומית"}
        if not docked:
            with self._chat_lock:
                self._chat_docked = False
                self._chat_rect = None
                self._chat_pending_nav_url = ""
            self._sync_chat_bounds()
            return {"success": True, "docked": False}

        acc_id, _prof = self._resolve_split_account(account_id)
        resolved_url = self._resolve_chat_studio_url(acc_id, url)
        with self._chat_lock:
            self._chat_docked = True
            self._chat_active_account_id = acc_id
            self._chat_rect = (float(rx), float(ry), float(rw), float(rh), float(vw), float(vh))
            existing = self._chat_views.get(acc_id)
        self._sync_chat_bounds(nav_url=resolved_url, force_nav=False)
        cur_url = str((existing.get("url") if existing else "") or resolved_url)
        return {"success": True, "docked": True, "account_id": acc_id, "url": cur_url}

    def _eval_chat_entry_js(self, entry: dict[str, Any], script: str, timeout: float = 4.0) -> Any:
        wv = entry.get("wv")
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if wv is None or main_native is None or not entry.get("ready"):
            return None
        try:
            from System import Action, String  # type: ignore
            from System.Threading.Tasks import Task, TaskScheduler  # type: ignore

            done_ev = threading.Event()
            holder: dict[str, Any] = {"val": None}

            def _on_done(task: Any) -> None:
                try:
                    raw = str(task.Result) if task.Result is not None else ""
                    holder["val"] = json.loads(raw) if raw else None
                except Exception:
                    holder["val"] = None
                finally:
                    done_ev.set()

            def _start() -> None:
                try:
                    core = getattr(wv, "CoreWebView2", None)
                    if core is None:
                        done_ev.set()
                        return
                    ui_sched = None
                    try:
                        ui_sched = TaskScheduler.FromCurrentSynchronizationContext()
                    except Exception:
                        ui_sched = None
                    t = core.ExecuteScriptAsync(script)
                    cb = Action[Task[String]](_on_done)
                    if ui_sched is not None:
                        t.ContinueWith(cb, ui_sched)
                    else:
                        t.ContinueWith(cb)
                except Exception:
                    done_ev.set()

            if getattr(main_native, "IsDisposed", False):
                return None
            if not getattr(main_native, "InvokeRequired", False):
                return None
            main_native.BeginInvoke(Action(_start))
            done_ev.wait(timeout=timeout)
            return holder["val"]
        except Exception:
            return None

    def chat_view_action(self, action: str = "", payload: str = "", account_id: str = "") -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "השרת עדיין לא מוכן"}
        if sys.platform != "win32":
            return {"success": False, "error": "תצוגת הצ׳אט המשובצת נתמכת כרגע ב-Windows"}
        acc_id, _prof = self._resolve_split_account(account_id or self._chat_active_account_id)
        with self._chat_lock:
            entry = self._chat_views.get(acc_id)
        act = str(action or "").strip().lower()
        if act == "clean_reload":
            if entry is None or entry.get("wv") is None:
                return {"success": False, "error": "חלון הצ׳אט לא קיים"}
            clean_u = self._resolve_chat_studio_url(acc_id, payload)
            entry["allowed_url"] = clean_u
            entry["url"] = clean_u
            entry["load_started_at"] = time.time()
            entry["page_ready"] = False
            entry["nav_failed"] = False
            entry["stalled_hidden"] = False
            entry["error"] = ""
            main_native = getattr(self._window, "native", None)
            wv = entry["wv"]
            try:
                from System import Action  # type: ignore
                def _do_clean_rel() -> None:
                    try:
                        if not wv.Visible:
                            wv.Visible = True
                            if main_native is not None:
                                try:
                                    main_native.Controls.SetChildIndex(wv, 0)
                                except Exception:
                                    pass
                            wv.BringToFront()
                        core = getattr(wv, "CoreWebView2", None)
                        if core is not None:
                            core.Navigate(clean_u)
                        else:
                            entry["pending_url"] = clean_u
                            try:
                                shared_env = self._resolve_shared_wv2_env_ui(main_native, str(entry.get("prof_dir") or ""))
                                wv.EnsureCoreWebView2Async(shared_env)
                            except Exception:
                                pass
                    except Exception:
                        pass
                if main_native is not None and getattr(main_native, "InvokeRequired", False):
                    main_native.BeginInvoke(Action(_do_clean_rel))
                else:
                    _do_clean_rel()
                return {"success": True, "account_id": acc_id, "url": clean_u}
            except Exception as exc:
                return {"success": False, "error": str(exc)}

        if entry is None or not entry.get("ready") or entry.get("wv") is None:
            return {"success": False, "error": "חלון הצ׳אט עדיין נטען"}

        from .chat_bridge import _JS_CLOSE_MENU, _JS_FIND_PLUS_AND_OPEN, _JS_READ_MENU_ITEMS, _js_click_menu_item

        if act == "reload":
            main_native = getattr(self._window, "native", None)
            wv = entry["wv"]
            try:
                from System import Action  # type: ignore
                def _do_rel() -> None:
                    try:
                        wv.Reload()
                    except Exception:
                        pass
                if main_native is not None and getattr(main_native, "InvokeRequired", False):
                    main_native.BeginInvoke(Action(_do_rel))
                else:
                    _do_rel()
                return {"success": True, "account_id": acc_id}
            except Exception as exc:
                return {"success": False, "error": str(exc)}

        if act == "set_url":
            clean_u = self._resolve_chat_studio_url(acc_id, payload)
            entry["allowed_url"] = clean_u
            entry["url"] = clean_u
            main_native = getattr(self._window, "native", None)
            wv = entry["wv"]
            try:
                from System import Action  # type: ignore
                def _do_nav() -> None:
                    core = getattr(wv, "CoreWebView2", None)
                    if core is not None:
                        core.Navigate(clean_u)
                if main_native is not None and getattr(main_native, "InvokeRequired", False):
                    main_native.BeginInvoke(Action(_do_nav))
                else:
                    _do_nav()
                return {"success": True, "account_id": acc_id, "url": clean_u}
            except Exception as exc:
                return {"success": False, "error": str(exc)}
        if act == "new_chat":
            opened = self._eval_chat_entry_js(entry, _JS_FIND_PLUS_AND_OPEN)
            if not isinstance(opened, dict) or not opened.get("ok"):
                return {"success": False, "error": (opened or {}).get("error", "כפתור שיחה חדשה לא נמצא בדף")}
            clicked = None
            for _ in range(9):
                time.sleep(0.08)
                menu = self._eval_chat_entry_js(entry, _JS_READ_MENU_ITEMS)
                if isinstance(menu, dict) and menu.get("items"):
                    clicked = self._eval_chat_entry_js(entry, _js_click_menu_item(pick_new=True))
                    break
            if not isinstance(clicked, dict) or not clicked.get("ok"):
                clicked = self._eval_chat_entry_js(entry, _js_click_menu_item(pick_new=True))
            if not isinstance(clicked, dict) or not clicked.get("ok"):
                self._eval_chat_entry_js(entry, _JS_CLOSE_MENU)
                return {"success": False, "error": (clicked or {}).get("error", "פתיחת שיחה חדשה נכשלה")}
            try:
                br = self._runtime.accounts.get_bridge(acc_id, ensure_window=False)
                if br is not None:
                    with br._lock:
                        br.active_title = "שיחה חדשה"
            except Exception:
                pass
            return {"success": True, "account_id": acc_id}

        if act == "select_chat":
            title = str(payload or "").strip()
            if not title:
                return {"success": False, "error": "חסרה כותרת שיחה"}
            opened = self._eval_chat_entry_js(entry, _JS_FIND_PLUS_AND_OPEN)
            if not isinstance(opened, dict) or not opened.get("ok"):
                return {"success": False, "error": (opened or {}).get("error", "תפריט שיחות לא נפתח")}
            for _ in range(14):
                time.sleep(0.09)
                menu = self._eval_chat_entry_js(entry, _JS_READ_MENU_ITEMS)
                if isinstance(menu, dict) and any(not it.get("isNew") for it in (menu.get("items") or [])):
                    break
            clicked = self._eval_chat_entry_js(entry, _js_click_menu_item(target_title=title, pick_new=False))
            if not isinstance(clicked, dict) or not clicked.get("ok"):
                time.sleep(0.22)
                clicked = self._eval_chat_entry_js(entry, _js_click_menu_item(target_title=title, pick_new=False))
            if not isinstance(clicked, dict) or not clicked.get("ok"):
                self._eval_chat_entry_js(entry, _JS_CLOSE_MENU)
                return {"success": False, "error": (clicked or {}).get("error", "השיחה לא נמצאה ברשימה")}
            try:
                br = self._runtime.accounts.get_bridge(acc_id, ensure_window=False)
                if br is not None:
                    with br._lock:
                        br.active_title = title
            except Exception:
                pass
            return {"success": True, "account_id": acc_id, "title": title}

        if act == "sync_history":
            opened = self._eval_chat_entry_js(entry, _JS_FIND_PLUS_AND_OPEN)
            if not isinstance(opened, dict) or not opened.get("ok"):
                if isinstance(opened, dict) and opened.get("busy"):
                    try:
                        br = self._runtime.accounts.get_bridge(acc_id, ensure_window=False)
                        if br is not None:
                            with br._lock:
                                cached_hist = list(br.history or [])
                                cached_title = str(br.active_title or "")
                            return {"success": True, "account_id": acc_id, "history": cached_hist, "active_title": cached_title, "busy": True}
                    except Exception:
                        pass
                return {"success": False, "error": (opened or {}).get("error", "לא ניתן לפתוח את רשימת השיחות")}
            menu = None
            for _ in range(14):
                time.sleep(0.09)
                cand = self._eval_chat_entry_js(entry, _JS_READ_MENU_ITEMS)
                if isinstance(cand, dict) and cand.get("items"):
                    menu = cand
                    if any(not it.get("isNew") for it in (cand.get("items") or [])):
                        break
            self._eval_chat_entry_js(entry, _JS_CLOSE_MENU)
            items = (menu or {}).get("items") or []
            cleaned = [it for it in items if not it.get("isNew")]
            active_title = str((menu or {}).get("activeTitle") or "").strip()
            try:
                br = self._runtime.accounts.get_bridge(acc_id, ensure_window=False)
                if br is not None:
                    with br._lock:
                        if cleaned:
                            br.history = cleaned
                        if active_title:
                            br.active_title = active_title
                if cleaned:
                    self._runtime.accounts.save_cached_history(acc_id, cleaned, active_title)
            except Exception:
                pass
            return {"success": True, "account_id": acc_id, "history": cleaned, "active_title": active_title}

    def _set_chat_wv_visible(self, wv: Any, visible: bool) -> None:
        if sys.platform != "win32" or wv is None:
            return
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if main_native is None:
            return
        try:
            from System import Action  # type: ignore
            def _apply() -> None:
                try:
                    if bool(getattr(wv, "Visible", False)) != bool(visible):
                        wv.Visible = bool(visible)
                        if visible:
                            try:
                                main_native.Controls.SetChildIndex(wv, 0)
                            except Exception:
                                pass
                            wv.BringToFront()
                except Exception:
                    pass
            if getattr(main_native, "InvokeRequired", False):
                main_native.BeginInvoke(Action(_apply))
            else:
                _apply()
        except Exception:
            pass

    def chat_view_state(self, account_id: str = "") -> dict[str, Any]:
        acc_id, _ = self._resolve_split_account(account_id or self._chat_active_account_id)
        with self._chat_lock:
            entry = self._chat_views.get(acc_id)
            docked = self._chat_docked
        if entry is None:
            return {
                "success": True,
                "account_id": acc_id,
                "docked": docked,
                "initialized": False,
                "page_ready": False,
                "nav_failed": False,
                "loading_stalled": False,
                "elapsed_sec": 0.0,
                "error": "",
                "url": self._resolve_chat_studio_url(acc_id),
                "title": "",
            }
        now = time.time()
        started_at = float(entry.get("load_started_at") or now)
        elapsed = max(0.0, now - started_at)
        page_ready = bool(entry.get("page_ready"))
        nav_failed = bool(entry.get("nav_failed"))
        init_err = bool(entry.get("error")) and not bool(entry.get("ready"))
        stalled = bool((not page_ready) and (nav_failed or init_err or elapsed >= 20.0))
        if stalled and docked and not entry.get("stalled_hidden") and entry.get("wv") is not None:
            entry["stalled_hidden"] = True
            self._set_chat_wv_visible(entry["wv"], False)
        return {
            "success": True,
            "account_id": acc_id,
            "docked": docked,
            "initialized": bool(entry.get("ready")),
            "page_ready": page_ready,
            "nav_failed": nav_failed,
            "loading_stalled": stalled,
            "elapsed_sec": round(elapsed, 1),
            "error": str(entry.get("error") or ""),
            "url": str(entry.get("url") or ""),
            "title": str(entry.get("title") or ""),
        }

    def get_docked_chat_running_state(self) -> dict[str, Any]:
        if sys.platform != "win32":
            return {"running": False, "title": ""}
        acc_id, _ = self._resolve_split_account(self._chat_active_account_id)
        with self._chat_lock:
            entry = self._chat_views.get(acc_id)
        if entry is None or not entry.get("ready") or entry.get("wv") is None:
            return {"running": False, "title": ""}
        js_check = r"""(() => {
  try {
    const isVis = (el) => {
      if (!el) return false;
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
      const cs = getComputedStyle(el);
      return cs.display !== "none" && cs.visibility !== "hidden" && parseFloat(cs.opacity || "1") > 0;
    };
    const btns = Array.from(document.querySelectorAll("button"));
    const stopBtn = document.querySelector("button.send-button.running, ms-run-button button.running") || btns.find((b) => {
      if (!isVis(b)) return false;
      if (b.closest("ms-add-media-menu, ms-mode-selector, ms-stt-button, [class*=bug], [class*=feedback]")) return false;
      const al = (b.getAttribute("aria-label") || "").toLowerCase();
      const tt = (b.getAttribute("mattooltip") || b.getAttribute("title") || "").toLowerCase();
      const txt = (b.innerText || "").trim().toLowerCase();
      if (/bug|feedback|report/.test(al + " " + tt)) return false;
      return al === "stop" || al.includes("stop generating") || al.includes("stop response") || al.includes("cancel") || tt === "stop" || tt.includes("stop") || txt === "stop" || txt === "עצור" || txt === "stop_circle";
    });
    let t = (document.title || "").replace(/\s*\|\s*Google AI Studio.*$/i, "").trim();
    return { running: Boolean(stopBtn), title: t.slice(0, 90) };
  } catch (e) {
    return { running: false, title: "" };
  }
})()"""
        res = self._eval_chat_entry_js(entry, js_check, timeout=1.5)
        if isinstance(res, dict):
            return {"running": bool(res.get("running")), "title": str(res.get("title") or "").strip()}
        return {"running": False, "title": str(entry.get("title") or "").strip()}

    def dispatch_trigger_to_docked_chat(
        self,
        account_id: str,
        prompt: str,
        *,
        chat_mode: str = "existing",
        chat_title: str = "",
        bound_first_prompt: str = "",
        on_bound_chat: Any = None,
        wait_ready_sec: float = 60.0,
    ) -> dict[str, Any]:
        """Send a trigger directly into the live docked chat WebView2 (works even when hidden in system tray)."""
        if self._runtime is None or sys.platform != "win32" or self._window is None:
            return {"handled": False}
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            return {"handled": True, "success": False, "error": "הודעת הטריגר ריקה"}
        acc_id, _ = self._resolve_split_account(account_id or self._chat_active_account_id)
        with self._chat_lock:
            entry = self._chat_views.get(acc_id)
        if entry is None or not entry.get("ready") or entry.get("wv") is None:
            return {"handled": False}

        mode = str(chat_mode or "existing").strip().lower()
        if mode not in ("existing", "new_then_continue", "always_new"):
            mode = "existing"
        want_title = str(chat_title or "").strip()
        if want_title == "__active__":
            want_title = ""
        bound_fp = str(bound_first_prompt or "").strip()
        if mode == "new_then_continue" and not want_title and not bound_fp:
            return {"handled": False}

        from .chat_bridge import (
            _JS_CHECK_SEND_STATUS,
            _JS_CLICK_SEND_BUTTON,
            _JS_PRESS_ENTER_PROMPT,
            _js_fill_prompt,
        )

        # Wait until docked chat composer is present and idle (works even while hidden in tray)
        deadline = time.time() + max(5.0, float(wait_ready_sec or 60.0))
        st_chk: dict[str, Any] | None = None
        while time.time() < deadline:
            if self._exiting_done or self._force_exit:
                return {"handled": True, "success": False, "error": "האפליקציה נסגרת"}
            cand = self._eval_chat_entry_js(entry, _JS_CHECK_SEND_STATUS, timeout=2.5)
            if isinstance(cand, dict) and cand.get("ok") and int(cand.get("draftLen", -1)) >= 0:
                st_chk = cand
                if not cand.get("running"):
                    break
            time.sleep(0.75)

        if not isinstance(st_chk, dict) or not st_chk.get("ok"):
            return {"handled": False}

        if mode == "always_new":
            nc = self.chat_view_action("new_chat", "", acc_id)
            if not nc.get("success"):
                return {"handled": False}
            time.sleep(0.6)
        elif want_title:
            sel = self.chat_view_action("select_chat", want_title, acc_id)
            if not sel.get("success"):
                return {"handled": False}
            time.sleep(0.55)

        filled = self._eval_chat_entry_js(entry, _js_fill_prompt(clean_prompt), timeout=4.0)
        if not isinstance(filled, dict) or not filled.get("ok"):
            return {
                "handled": True,
                "success": False,
                "error": (filled or {}).get("error", "הזנת ההודעה לתיבת הצ׳אט המשובצת נכשלה"),
            }

        clicked_info: dict[str, Any] | None = None
        for _ in range(16):
            time.sleep(0.08)
            res = self._eval_chat_entry_js(entry, _JS_CLICK_SEND_BUTTON, timeout=3.0)
            if isinstance(res, dict) and res.get("ok") and res.get("clicked"):
                clicked_info = res
                break
            if isinstance(res, dict) and not res.get("waiting"):
                return {
                    "handled": True,
                    "success": False,
                    "error": res.get("error", "כפתור השליחה בצ׳אט המשובץ לא אותר"),
                }

        if clicked_info is None:
            self._eval_chat_entry_js(entry, _JS_PRESS_ENTER_PROMPT, timeout=2.5)

        verified = False
        last_status: dict[str, Any] | None = None
        for _ in range(8):
            time.sleep(0.14)
            chk = self._eval_chat_entry_js(entry, _JS_CHECK_SEND_STATUS, timeout=2.5)
            if isinstance(chk, dict):
                last_status = chk
                if chk.get("running") or chk.get("draftLen") == 0:
                    verified = True
                    break

        if not verified:
            return {
                "handled": True,
                "success": False,
                "error": (
                    "ההודעה הוקלדה בצ׳אט המשובץ אך כפתור השליחה נשאר לא פעיל"
                    if clicked_info is None
                    else "נלחץ כפתור השליחה בצ׳אט המשובץ אך ההודעה לא נשלחה"
                ),
                "detail": last_status,
            }

        try:
            if callable(on_bound_chat) and want_title:
                on_bound_chat(want_title, bound_fp or clean_prompt[:140])
        except Exception:
            pass
        return {
            "handled": True,
            "success": True,
            "route": "docked_webview",
            "account_id": acc_id,
            "selected_chat_title": want_title or "__active__",
            "chat_mode": mode,
        }

    def sync_docked_trigger_chat(self, account_id: str, chat_title: str = "", chat_mode: str = "existing") -> None:
        if self._runtime is None or sys.platform != "win32":
            return
        acc_id, _ = self._resolve_split_account(account_id or self._chat_active_account_id)
        deadline = time.time() + 6.0
        entry = None
        while time.time() < deadline:
            with self._chat_lock:
                entry = self._chat_views.get(acc_id)
            if entry is not None and entry.get("ready") and entry.get("page_ready"):
                break
            time.sleep(0.45)
        if entry is None or not entry.get("ready"):
            return
        clean_t = str(chat_title or "").strip()
        if clean_t and clean_t not in ("__active__", "שיחה חדשה"):
            res = self.chat_view_action("select_chat", clean_t, acc_id)
            if not res.get("success"):
                time.sleep(0.8)
                self.chat_view_action("select_chat", clean_t, acc_id)
        elif str(chat_mode or "").strip().lower() in ("always_new", "new_then_continue"):
            time.sleep(1.2)
            self.chat_view_action("sync_history", "", acc_id)

    def chat_toggle_window(self, visible: Any = None, account_id: str | None = None) -> dict[str, Any]:
        if self._runtime is None:
            return {"success": False, "error": "שרת הצ׳אט לא מחובר מקומית"}
        self._runtime.accounts.set_window_factory(self.create_account_window)
        br = self._runtime.accounts.get_bridge(account_id or None, ensure_window=True)
        return br.toggle_window(visible)

    def chat_pick_files(self) -> dict[str, Any]:
        if self._window is None:
            return {"success": False, "files": [], "error": "החלון אינו זמין"}
        try:
            import webview  # type: ignore

            dlg_const = getattr(getattr(webview, "FileDialog", None), "OPEN", getattr(webview, "OPEN_DIALOG", 10))
            paths = self._window.create_file_dialog(dlg_const, allow_multiple=True)
            return {"success": True, "files": [str(p) for p in (paths or [])]}
        except Exception as exc:
            return {"success": False, "files": [], "error": str(exc)}

    def minimize(self) -> None:
        if sys.platform == "win32" and self._minimize_to_tray:
            self.hide_to_tray()
            return
        if self._window is not None:
            self._window.minimize()

    def close(self) -> None:
        if sys.platform == "win32" and self._minimize_to_tray and not self._force_exit:
            self.hide_to_tray()
            return
        self.exit_app()

    def _dispose_all_resources(self) -> None:
        with self._exiting_lock:
            if self._exiting_done:
                return
            self._exiting_done = True
        self._force_exit = True
        self._allow_bg_destroy = True
        try:
            self._voice_hook_stop.set()
        except Exception:
            pass
        try:
            self.untrack_agent_windows(clear_all=True, clear_claimed=True)
        except Exception:
            pass

        with self._split_lock:
            self._split_docked = False
            split_entries = [ent for tlist in self._split_tabs.values() for ent in tlist]
            for ent in self._split_views.values():
                if ent not in split_entries:
                    split_entries.append(ent)
            self._split_tabs.clear()
            self._split_active_tab.clear()
            self._split_views.clear()
        with self._chat_lock:
            self._chat_docked = False
            chat_entries = list(self._chat_views.values())
            self._chat_views.clear()
        all_docked = split_entries + chat_entries
        main_native = getattr(self._window, "native", None) if self._window is not None else None

        def _dispose_ui_controls() -> None:
            for ent in all_docked:
                wv = ent.get("wv")
                if wv is not None:
                    try:
                        if main_native is not None and not getattr(main_native, "IsDisposed", False):
                            main_native.Controls.Remove(wv)
                        if not getattr(wv, "IsDisposed", False):
                            wv.Dispose()
                    except Exception:
                        pass
            try:
                if self._voice_pill_timer is not None:
                    self._voice_pill_timer.Stop()
                    self._voice_pill_timer.Dispose()
                    self._voice_pill_timer = None
                if self._voice_pill_form is not None and not getattr(self._voice_pill_form, "IsDisposed", False):
                    self._voice_pill_form.Dispose()
                    self._voice_pill_form = None
            except Exception:
                pass
            try:
                if self._tray_icon is not None:
                    self._tray_icon.Visible = False
                    self._tray_icon.Dispose()
                    self._tray_icon = None
            except Exception:
                pass
            try:
                if self._tray_menu is not None:
                    self._tray_menu.Dispose()
                    self._tray_menu = None
            except Exception:
                pass
            try:
                if main_native is not None and not getattr(main_native, "IsDisposed", False):
                    browser = getattr(main_native, "browser", None)
                    mwv = getattr(browser, "webview", None) if browser is not None else None
                    if mwv is not None and not getattr(mwv, "IsDisposed", False):
                        mwv.Dispose()
            except Exception:
                pass

        if sys.platform == "win32":
            try:
                if main_native is not None and not getattr(main_native, "IsDisposed", False) and getattr(main_native, "InvokeRequired", False):
                    from System import Action  # type: ignore
                    disp_ev = threading.Event()
                    def _run_disp() -> None:
                        try:
                            _dispose_ui_controls()
                        finally:
                            disp_ev.set()
                    main_native.BeginInvoke(Action(_run_disp))
                    disp_ev.wait(timeout=2.5)
                else:
                    _dispose_ui_controls()
            except Exception:
                pass

        auth_win = self._take_auth_window()
        if auth_win is not None:
            _destroy_win_safe(auth_win)

        with self._bg_chat_lock:
            bg_win = self._bg_chat_window
            self._bg_chat_window = None
        if bg_win is not None:
            _destroy_win_safe(bg_win)

        if self._runtime is not None:
            try:
                self._runtime.triggers.stop()
            except Exception:
                pass
            try:
                self._runtime.accounts.stop_all()
            except Exception:
                pass
            try:
                self._runtime.cloud.stop_sync()
            except Exception:
                pass
            try:
                self._runtime.cua.close()
            except Exception:
                pass

        if self._embedded_refs:
            try:
                _rt, httpd, _ = self._embedded_refs
                try:
                    httpd.shutdown()
                except Exception:
                    pass
                httpd.server_close()
            except Exception:
                pass

    def exit_app(self) -> None:
        base_dir = self._get_base_dir()
        prof_dir = None
        try:
            if self._runtime is not None:
                prof_dir = getattr(self._runtime.cfg, "webview_profile_dir", None)
        except Exception:
            pass

        self._dispose_all_resources()

        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass

        if sys.platform == "win32":
            try:
                from System.Windows.Forms import Application  # type: ignore
                Application.Exit()
            except Exception:
                pass
            if base_dir is not None:
                _terminate_app_webview_processes(base_dir, prof_dir, os.getpid())

    def toggle_fullscreen(self) -> None:
        if self._window is None:
            return
        if sys.platform != "win32":
            self._window.toggle_fullscreen()
            return
        try:
            from System import Action  # type: ignore
            from System.Drawing import Rectangle  # type: ignore
            from System.Windows.Forms import FormWindowState, Screen  # type: ignore

            native = getattr(self._window, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                self._window.toggle_fullscreen()
                return

            def _toggle_max() -> None:
                try:
                    if getattr(native, "IsDisposed", False):
                        return
                    scr = Screen.FromControl(native)
                    wa = scr.WorkingArea
                    sb = scr.Bounds
                    target_max = Rectangle(
                        int(wa.X - sb.X),
                        int(wa.Y - sb.Y),
                        int(wa.Width),
                        int(wa.Height),
                    )
                    if native.MaximizedBounds != target_max:
                        native.MaximizedBounds = target_max
                    if native.WindowState == FormWindowState.Maximized:
                        native.WindowState = FormWindowState.Normal
                        if self._saved_normal_bounds is not None:
                            native.Bounds = self._saved_normal_bounds
                    else:
                        self._saved_normal_bounds = native.Bounds
                        native.WindowState = FormWindowState.Maximized
                    native.PerformLayout()
                    self._sync_chat_bounds()
                    if self._split_docked:
                        self._sync_split_bounds()
                except Exception:
                    pass

            if getattr(native, "InvokeRequired", False):
                native.BeginInvoke(Action(_toggle_max))
            else:
                _toggle_max()
            self._eval_main_js_async(
                "setTimeout(() => { window.syncDockedChatRect && window.syncDockedChatRect(true); }, 60);"
            )
        except Exception:
            try:
                self._window.toggle_fullscreen()
            except Exception:
                pass


def _is_ui_server_alive(port: int) -> bool:
    url = f"http://127.0.0.1:{port}/ui/state"
    try:
        with urllib.request.urlopen(url, timeout=1.2) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return bool(data.get("success"))
    except Exception:
        return False
    return False


def _open_browser_app_fallback(url: str) -> None:
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("PROGRAMFILES", "C:\\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", "C:\\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", "C:\\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", "C:\\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
        for exe in candidates:
            if exe.exists():
                subprocess.Popen([str(exe), f"--app={url}", "--window-size=1180,760"])
                return
    elif sys.platform == "darwin":
        chrome_mac = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if chrome_mac.exists():
            subprocess.Popen([str(chrome_mac), f"--app={url}", "--window-size=1180,760"])
            return
        edge_mac = Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
        if edge_mac.exists():
            subprocess.Popen([str(edge_mac), f"--app={url}", "--window-size=1180,760"])
            return
    else:
        for bin_name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(bin_name)
            if found:
                subprocess.Popen([found, f"--app={url}", "--window-size=1180,760"])
                return
    webbrowser.open(url)


def _terminate_app_webview_processes(base_dir: Path, profile_dir: Path | None, owner_pid: int) -> None:
    if sys.platform != "win32":
        return
    import base64

    base_norm = str(base_dir.resolve()).lower()
    app_norm = str(get_app_base_dir().resolve()).lower()
    prof_norm = str(profile_dir.resolve()).lower() if profile_dir else str((base_dir / "webview_profile").resolve()).lower()
    profs_norm = str((base_dir / "webview_profiles").resolve()).lower()
    ps_lines = [
        f"$owner = {int(owner_pid)}",
        f"$base = {json.dumps(base_norm)}",
        f"$app = {json.dumps(app_norm)}",
        f"$prof = {json.dumps(prof_norm)}",
        f"$profs = {json.dumps(profs_norm)}",
        '$procs = Get-CimInstance Win32_Process -Filter "Name like \'msedgewebview2%\'" -ErrorAction SilentlyContinue',
        "foreach ($pr in $procs) {",
        "  $p = [int]$pr.ProcessId",
        "  $ppid = [int]$pr.ParentProcessId",
        "  $cmd = if ($pr.CommandLine) { $pr.CommandLine.ToLowerInvariant() } else { '' }",
        "  if ($ppid -eq $owner -or $cmd.Contains($prof) -or $cmd.Contains($profs) -or $cmd.Contains($base) -or $cmd.Contains($app)) {",
        "    & taskkill /F /T /PID $p 2>$null | Out-Null",
        "  }",
        "}",
    ]
    encoded = base64.b64encode("\n".join(ps_lines).encode("utf-16-le")).decode("ascii")
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def _wake_existing_instance(port: int) -> bool:
    url = f"http://127.0.0.1:{port}/ui/window/show"
    for _ in range(3):
        try:
            req = urllib.request.Request(
                url,
                data=b"{}",
                method="POST",
                headers={"Content-Type": "application/json", "X-UI-Client": "1"},
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def _acquire_single_instance_mutex(port: int) -> tuple[Any, bool]:
    if sys.platform != "win32":
        return None, False
    try:
        import ctypes

        name = f"Local\\GeminiControl_SingleInstance_{int(port)}"
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, name)
        already = ctypes.windll.kernel32.GetLastError() == 183
        return handle, already
    except Exception:
        return None, False


def _release_single_instance_mutex(handle: Any) -> None:
    if sys.platform != "win32" or not handle:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.ReleaseMutex(handle)
        ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        pass


def _cleanup_existing_cua_instances(port: int, base_dir: Path, profile_dir: Path) -> None:
    if sys.platform != "win32":
        return
    import base64

    my_pid = os.getpid()
    base_norm = str(base_dir.resolve()).lower()
    prof_norm = str(profile_dir.resolve()).lower()
    ps_lines = [
        f"$me = {my_pid}",
        f"$port = {int(port)}",
        f"$base = {json.dumps(base_norm)}",
        f"$prof = {json.dumps(prof_norm)}",
        f"$app = {json.dumps(str(get_app_base_dir().resolve()).lower())}",
        "$procs = Get-CimInstance Win32_Process -Filter \"Name like 'python%' or Name like 'msedgewebview2%' or Name like 'geminicontrol%'\" -ErrorAction SilentlyContinue",
        "$parentMap = @{}",
        "foreach ($pr in $procs) { $parentMap[[int]$pr.ProcessId] = [int]$pr.ParentProcessId }",
        "$ancestors = New-Object System.Collections.Generic.HashSet[int]",
        "$cur = $me",
        "for ($i = 0; $i -lt 12 -and $cur -gt 0; $i++) {",
        "  [void]$ancestors.Add($cur)",
        "  if ($parentMap.ContainsKey($cur)) { $cur = $parentMap[$cur] } else { break }",
        "}",
        "$pids = New-Object System.Collections.Generic.HashSet[int]",
        "Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $op = [int]$_.OwningProcess; if ($op -gt 0 -and -not $ancestors.Contains($op)) { [void]$pids.Add($op) } }",
        "foreach ($pr in $procs) {",
        "  $p = [int]$pr.ProcessId",
        "  if ($p -gt 0 -and -not $ancestors.Contains($p)) {",
        "    $cmd = if ($pr.CommandLine) { $pr.CommandLine.ToLowerInvariant() } else { '' }",
        "    $nm = if ($pr.Name) { $pr.Name.ToLowerInvariant() } else { '' }",
        "    if ((($nm -like 'python*') -or ($nm -like 'geminicontrol*')) -and ($cmd.Contains('app.desktop') -or (($cmd.Contains($base) -or $cmd.Contains($app)) -and ($cmd.Contains('--port ' + $port) -or ($nm -like 'geminicontrol*'))))) { [void]$pids.Add($p) }",
        "    elseif (($nm -like 'msedgewebview2*') -and ($cmd.Contains($prof) -or $cmd.Contains($base) -or $cmd.Contains($app))) { [void]$pids.Add($p) }",
        "  }",
        "}",
        "foreach ($id in $pids) { & taskkill /F /PID $id 2>$null | Out-Null }",
        "$deadline = (Get-Date).AddSeconds(2.5)",
        "while ((Get-Date) -lt $deadline) {",
        "  $alive = $false",
        "  foreach ($id in $pids) { if (Get-Process -Id $id -ErrorAction SilentlyContinue) { $alive = $true; break } }",
        "  if (-not $alive) { break }",
        "  Start-Sleep -Milliseconds 120",
        "}",
    ]
    encoded = base64.b64encode("\n".join(ps_lines).encode("utf-16-le")).decode("ascii")
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        time.sleep(0.55)
    except Exception:
        pass


def _handle_toast_uri_cli(uri_str: str) -> int:
    try:
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.user32.AllowSetForegroundWindow(ctypes.c_uint(0xFFFFFFFF))
            except Exception:
                pass
        parsed = urllib.parse.urlparse(str(uri_str or "").strip())
        qs = urllib.parse.parse_qs(parsed.query)
        port_raw = (qs.get("port") or [""])[0]
        port = int(port_raw) if str(port_raw).isdigit() else int(load_config().port)
        action_host = (parsed.netloc or parsed.path.strip("/") or "").strip().lower()
        if action_host == "confirm":
            cid = str((qs.get("id") or [""])[0] or "").strip()
            conf_raw = str((qs.get("confirmed") or ["0"])[0] or "").strip().lower()
            confirmed = conf_raw in ("1", "true", "yes")
            if cid:
                payload = json.dumps({
                    "action": "confirm_action",
                    "confirmation_id": cid,
                    "confirmed": confirmed,
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/ui/control",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3.5) as _resp:
                    _resp.read()
        elif action_host == "open":
            _wake_existing_instance(port)
    except Exception:
        pass
    return 0


def _disable_windows_power_throttling() -> None:
    """Prevent Windows 11 Efficiency Mode / EcoQoS from throttling triggers while minimized or in tray."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        class _PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
            _fields_ = [
                ("Version", ctypes.c_ulong),
                ("ControlMask", ctypes.c_ulong),
                ("StateMask", ctypes.c_ulong),
            ]

        state = _PROCESS_POWER_THROTTLING_STATE()
        state.Version = 1
        state.ControlMask = 0x1  # PROCESS_POWER_THROTTLING_EXECUTION_SPEED
        state.StateMask = 0x0    # Explicitly opt out of throttling
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
        k32.SetProcessInformation.restype = ctypes.c_int
        k32.SetProcessInformation(k32.GetCurrentProcess(), 4, ctypes.byref(state), ctypes.sizeof(state))
    except Exception:
        pass


def main() -> int:
    multiprocessing.freeze_support()
    _disable_windows_power_throttling()
    if sys.platform == "win32":
        os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", WindowApi._build_webview2_browser_args())
    if "--toast-uri" in sys.argv[1:]:
        idx = sys.argv.index("--toast-uri")
        uri_val = sys.argv[idx + 1] if (idx + 1) < len(sys.argv) else ""
        return _handle_toast_uri_cli(uri_val)
    if "--cloud-auth-window" in sys.argv[1:]:
        sys.argv = [sys.argv[0], *[arg for arg in sys.argv[1:] if arg != "--cloud-auth-window"]]
        from .cloud_auth_window import main as _cloud_auth_main

        return _cloud_auth_main()

    parser = argparse.ArgumentParser(description="Gemini Control Desktop UI (Windows & macOS)")
    parser.add_argument("--port", type=int, default=None, help="Server port (default from config.json)")
    parser.add_argument("--safety-mode", choices=["full_access", "safe"], default=None)
    parser.add_argument("--headless", action="store_true", help="Run server without opening GUI window")
    parser.add_argument("--replace", action="store_true", help="Stop conflicting existing server/UI processes on this port/profile first")
    parser.add_argument("--onboarding", action="store_true", help="Start directly in onboarding wizard window")
    parser.add_argument("--onboarding-step", type=int, default=0, help="Onboarding step number (3 or 4)")
    parser.add_argument("--from-installer", action="store_true", help="Launched smoothly from Setup installer")
    parser.add_argument("--win-x", type=int, default=None, help="Initial window X coordinate")
    parser.add_argument("--win-y", type=int, default=None, help="Initial window Y coordinate")
    parser.add_argument("--win-w", type=int, default=None, help="Initial window width")
    parser.add_argument("--win-h", type=int, default=None, help="Initial window height")
    args = parser.parse_args()

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GeminiControl.Desktop.App")
        except Exception:
            pass

    cfg = load_config(port_override=args.port)
    port = cfg.port
    url = f"http://127.0.0.1:{port}/ui"

    if args.replace and not args.headless:
        _cleanup_existing_cua_instances(port, cfg.base_dir, cfg.webview_profile_dir)

    mutex_handle = None
    if not args.headless:
        mutex_handle, already_running = _acquire_single_instance_mutex(port)
        if already_running or _is_ui_server_alive(port):
            if _wake_existing_instance(port):
                _release_single_instance_mutex(mutex_handle)
                return 0
            if already_running and _is_ui_server_alive(port):
                _release_single_instance_mutex(mutex_handle)
                return 0

    embedded = None
    if not _is_ui_server_alive(port):
        embedded = start_embedded_server(port=port, safety_mode=args.safety_mode)

    if args.headless:
        print(f"cua-control-server running headless on http://127.0.0.1:{port}", flush=True)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            if embedded:
                runtime, httpd, _ = embedded
                runtime.cua.close()
                httpd.server_close()
        return 0

    try:
        import webview  # type: ignore

        needs_onb = bool(embedded and embedded[0].needs_onboarding())
        is_onboarding = bool(
            args.onboarding
            or (args.onboarding_step and (not args.from_installer or needs_onb))
            or needs_onb
        )
        init_step = args.onboarding_step if args.onboarding_step in (3, 4) else 3
        win_url = f"{url}?onboarding=1&step={init_step}" if is_onboarding else url
        if is_onboarding:
            init_w, init_h = 660, 540
            init_min = (520, 440)
            init_bg = "#FFFFFF"
        else:
            init_w, init_h = 1260, 780
            init_min = (340, 300)
            init_bg = "#070B1E"

        api = WindowApi(port=port)
        api._is_onboarding_mode = is_onboarding
        if embedded:
            api.attach_runtime(embedded[0])
            api.attach_embedded(embedded)
        api.set_mutex_handle(mutex_handle)
        create_kw: dict[str, Any] = {
            "url": win_url,
            "js_api": api,
            "width": init_w,
            "height": init_h,
            "min_size": init_min,
            "frameless": True,
            "easy_drag": False,
            "background_color": init_bg,
            "text_select": True,
        }
        def _patch_edgechromium_bg_args() -> None:
            if sys.platform != "win32":
                return
            try:
                import webview.platforms.edgechromium as _ec  # type: ignore
                if getattr(_ec.EdgeChrome, "_gc_bg_args_patched", False):
                    return
                _orig_edge_init = _ec.EdgeChrome.__init__

                def _gc_edge_init(self_ec: Any, form: Any, win_obj: Any, cache_dir: Any) -> None:
                    try:
                        self_ec.pywebview_window = win_obj
                        self_ec.webview = _ec.WebView2()
                        props = _ec.CoreWebView2CreationProperties()
                        rt_path = _ec.webview_settings.get("WEBVIEW2_RUNTIME_PATH")
                        if rt_path:
                            rt_s = str(rt_path)
                            if not os.path.isabs(rt_s):
                                rt_s = os.path.join(_ec.get_app_root(), rt_s)
                            if os.path.exists(rt_s):
                                props.BrowserExecutableFolder = rt_s
                        props.UserDataFolder = cache_dir
                        self_ec.user_data_folder = props.UserDataFolder
                        props.set_IsInPrivateModeEnabled(_ec._state["private_mode"])
                        props.AdditionalBrowserArguments = WindowApi._build_webview2_browser_args()
                        self_ec.webview.CreationProperties = props
                        self_ec.form = form
                        form.Controls.Add(self_ec.webview)
                        self_ec.js_results = {}
                        self_ec.js_result_semaphore = _ec.Semaphore(0)
                        self_ec.webview.Dock = _ec.WinForms.DockStyle.Fill
                        self_ec.webview.BringToFront()
                        self_ec.webview.CoreWebView2InitializationCompleted += self_ec.on_webview_ready
                        self_ec.webview.NavigationStarting += self_ec.on_navigation_start
                        self_ec.webview.NavigationCompleted += self_ec.on_navigation_completed
                        self_ec.webview.WebMessageReceived += self_ec.on_script_notify
                        self_ec.syncContextTaskScheduler = _ec.TaskScheduler.FromCurrentSynchronizationContext()
                        self_ec.webview.DefaultBackgroundColor = _ec.Color.FromArgb(
                            255,
                            int(win_obj.background_color.lstrip("#")[0:2], 16),
                            int(win_obj.background_color.lstrip("#")[2:4], 16),
                            int(win_obj.background_color.lstrip("#")[4:6], 16),
                        )
                        if win_obj.transparent:
                            self_ec.webview.DefaultBackgroundColor = _ec.Color.Transparent
                        self_ec.url = None
                        self_ec.ishtml = False
                        self_ec.html = _ec.DEFAULT_HTML
                        self_ec.webview.EnsureCoreWebView2Async(None)
                    except Exception:
                        _orig_edge_init(self_ec, form, win_obj, cache_dir)

                _ec.EdgeChrome.__init__ = _gc_edge_init
                setattr(_ec.EdgeChrome, "_gc_bg_args_patched", True)
            except Exception:
                pass

        _patch_edgechromium_bg_args()
        window = webview.create_window("Gemini Control", **create_kw)
        api.attach(window)
        _configure_webview2_permissions(window, allow_accel=True)

        _ui_loaded = {"ok": False}
        try:
            window.events.loaded += lambda *_: _ui_loaded.__setitem__("ok", True)
        except Exception:
            pass

        def _patch_winforms_safe_move() -> None:
            if sys.platform != "win32":
                return
            try:
                import webview.platforms.winforms as _wf  # type: ignore
                from System import Action  # type: ignore
                from System.Drawing import Point  # type: ignore

                form_cls = _wf.BrowserView.BrowserForm
                if not getattr(form_cls, "_gc_safe_move_patched", False):
                    def _safe_move(self_form: Any, x: Any, y: Any) -> None:
                        scale = getattr(self_form, "_scale", 1) or 1
                        x_phys = int(round(x * scale)) if scale != 1 else int(round(x))
                        y_phys = int(round(y * scale)) if scale != 1 else int(round(y))
                        def _do_move() -> None:
                            try:
                                if not getattr(self_form, "IsDisposed", False):
                                    self_form.Location = Point(x_phys, y_phys)
                            except Exception:
                                pass
                        try:
                            self_form.BeginInvoke(Action(_do_move))
                        except Exception:
                            _do_move()

                    form_cls.move = _safe_move
                    setattr(form_cls, "_gc_safe_move_patched", True)
            except Exception:
                pass

        def _attach_main_webview_watchdog() -> None:
            if sys.platform != "win32":
                return
            init_state: dict[str, Any] = {"hooked": False, "core_ok": False, "failed": False, "err": ""}

            def _probe_on_ui() -> None:
                try:
                    native = getattr(window, "native", None)
                    browser = getattr(native, "browser", None) if native is not None else None
                    mwv = getattr(browser, "webview", None) if browser is not None else None
                    if mwv is None:
                        return
                    if not init_state["hooked"]:
                        init_state["hooked"] = True
                        def _on_main_init(_s: Any, margs: Any) -> None:
                            try:
                                if getattr(margs, "IsSuccess", False):
                                    init_state["core_ok"] = True
                                else:
                                    init_state["failed"] = True
                                    init_state["err"] = str(getattr(margs, "InitializationException", "") or "")
                            except Exception:
                                pass
                        try:
                            mwv.CoreWebView2InitializationCompleted += _on_main_init
                        except Exception:
                            pass
                    if getattr(mwv, "CoreWebView2", None) is not None:
                        init_state["core_ok"] = True
                except Exception:
                    pass

            deadline = time.time() + 10.0
            while time.time() < deadline:
                if _ui_loaded["ok"] or init_state["core_ok"]:
                    return
                if init_state["failed"]:
                    break
                try:
                    native = getattr(window, "native", None)
                    if native is not None:
                        if getattr(native, "InvokeRequired", False):
                            from System import Action  # type: ignore
                            native.BeginInvoke(Action(_probe_on_ui))
                        else:
                            _probe_on_ui()
                except Exception:
                    pass
                time.sleep(0.25)

            if not _ui_loaded["ok"] and not init_state["core_ok"]:
                reason = init_state["err"] or "timeout"
                print(f"[desktop] Main WebView2 failed ({reason}); falling back to browser app mode.", file=sys.stderr, flush=True)
                _open_browser_app_fallback(url)
                try:
                    window.destroy()
                except Exception:
                    pass

        def _on_ui_ready() -> None:
            _patch_winforms_safe_move()
            try:
                api.setup_window_tray_hooks()
            except Exception:
                pass
            if is_onboarding:
                if args.win_x is not None and args.win_y is not None and args.win_w is not None and args.win_h is not None:
                    api._apply_main_window_physical_bounds(int(args.win_x), int(args.win_y), int(args.win_w), int(args.win_h))
                else:
                    api._resize_main_window_centered(init_w, init_h, min_w=init_min[0], min_h=init_min[1])
            threading.Thread(target=_attach_main_webview_watchdog, daemon=True).start()
            if is_onboarding:
                return
            time.sleep(0.9)
            try:
                api.chat_init()
            except Exception:
                pass

        webview.start(
            _on_ui_ready,
            debug=False,
            private_mode=False,
            storage_path=str(cfg.webview_profile_dir),
        )
    except Exception:
        _open_browser_app_fallback(url)
        if embedded:
            print(f"Gemini Control UI opened in browser app mode at {url}", flush=True)
            try:
                while True:
                    time.sleep(1.0)
            except KeyboardInterrupt:
                pass
    finally:
        try:
            api._dispose_all_resources()
        except Exception:
            pass
        _release_single_instance_mutex(mutex_handle)
        if sys.platform == "win32":
            _terminate_app_webview_processes(cfg.base_dir, cfg.webview_profile_dir, os.getpid())
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
