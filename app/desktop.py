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
from .config import get_app_base_dir, load_config, resolve_app_asset, save_config
from .server import start_embedded_server

DEFAULT_TEMPLATE_STUDIO_URL = "https://ai.studio/apps/5d297ebc-b5e7-42b2-9e1c-bf01c7977983"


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
        self._tr_lock = threading.Lock()
        self._tr_cache: dict[str, str] = {}
        self._notify_lock = threading.Lock()
        self._notified_conf_ids: set[str] = set()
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
        _apply_win32_window_icon(self._window, self._get_base_dir())
        if self._tray_hooks_attached:
            return
        self._tray_hooks_attached = True

        def _attach_ui() -> None:
            try:
                from System import Action  # type: ignore
                from System.Windows.Forms import FormWindowState  # type: ignore

                native = getattr(self._window, "native", None)
                if native is None or getattr(native, "IsDisposed", False):
                    return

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
                    except Exception:
                        pass

                def _do_hook() -> None:
                    _sync_max_bounds()
                    try:
                        self._ensure_tray_icon_ui()
                    except Exception:
                        pass
                    try:
                        def _on_resize(_s: Any = None, _e: Any = None) -> None:
                            _sync_max_bounds()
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
                    except Exception:
                        pass

                if getattr(native, "InvokeRequired", False):
                    native.BeginInvoke(Action(_do_hook))
                else:
                    _do_hook()
            except Exception:
                pass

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
        _attach_ui()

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
        tool_name = str(conf.get("tool_name") or "פעולה").strip()
        hint = str(conf.get("hint") or "").strip()
        title = "Gemini Control - נדרש אישור פעולה"
        body = f"כלי: {tool_name}" + (f"\n{hint[:160]}" if hint else "\nפתח את החלון כדי לאשר או לדחות.")

        def _show_on_ui() -> None:
            try:
                import ctypes
                from System import Action  # type: ignore
                from System.Drawing import Bitmap, Icon, SystemIcons  # type: ignore
                from System.Windows.Forms import NotifyIcon, ToolTipIcon  # type: ignore

                native = getattr(self._window, "native", None) if self._window is not None else None

                def _exec_ui() -> None:
                    try:
                        ni = self._ensure_tray_icon_ui()
                        if ni is not None:
                            ni.ShowBalloonTip(7000, title, body, ToolTipIcon.Warning)
                    except Exception:
                        pass
                    try:
                        if native is not None and not getattr(native, "IsDisposed", False):
                            class FLASHWINFO(ctypes.Structure):
                                _fields_ = [
                                    ("cbSize", ctypes.c_uint),
                                    ("hwnd", ctypes.c_void_p),
                                    ("dwFlags", ctypes.c_uint),
                                    ("uCount", ctypes.c_uint),
                                    ("dwTimeout", ctypes.c_uint),
                                ]
                            hwnd = int(native.Handle.ToInt64())
                            fi = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x00000003 | 0x0000000C, 5, 0)
                            ctypes.windll.user32.FlashWindowEx(ctypes.byref(fi))
                    except Exception:
                        pass

                if native is not None and getattr(native, "InvokeRequired", False):
                    native.BeginInvoke(Action(_exec_ui))
                else:
                    _exec_ui()
            except Exception:
                pass

        threading.Thread(target=_show_on_ui, daemon=True, name="win-toast").start()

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
        args = "--disable-features=ElasticOverscroll"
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

    def _enqueue_wv2_init_ui(self, prof_dir: str, start_cb: Any) -> None:
        key = _normalize_profile_dir_str(prof_dir) or "__default__"
        q = self._wv2_init_queues.setdefault(key, {"active": False, "pending": []})
        if not q["active"]:
            q["active"] = True
            try:
                start_cb()
            except Exception:
                self._finish_wv2_init_ui(key)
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
        while q["pending"]:
            nxt = q["pending"].pop(0)
            q["active"] = True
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

    def _get_or_create_split_entry_ui(self, main_native: Any, acc_id: str, prof_dir: str, initial_url: str) -> dict[str, Any]:
        with self._split_lock:
            existing = self._split_views.get(acc_id)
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
        from System.Drawing import Rectangle  # type: ignore
        from System.Windows.Forms import DockStyle  # type: ignore

        start_url = self._normalize_browser_url(initial_url, default="https://www.google.com")
        entry: dict[str, Any] = {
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
                ctrl.EnsureCoreWebView2Async(None)

            self._enqueue_wv2_init_ui(prof_key, _start_init)

        wv = _create_wv(prof_dir)
        entry["wv"] = wv
        _attach_and_init(wv, prof_dir)

        with self._split_lock:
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
                            items = list(self._split_views.items())
                        for oid, ent in items:
                            wv = ent.get("wv")
                            if wv is None:
                                continue
                            if self._is_bg_provision_active(oid):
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
                        items = list(self._split_views.items())
                    for oid, ent in items:
                        owv = ent.get("wv")
                        if owv is None:
                            continue
                        if oid != acc_id:
                            if self._is_bg_provision_active(oid):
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

    def split_browser_state(self, account_id: str = "") -> dict[str, Any]:
        acc_id, _ = self._resolve_split_account(account_id or self._split_active_account_id)
        with self._split_lock:
            entry = self._split_views.get(acc_id)
            docked = self._split_docked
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

            template_app_id = self._extract_app_id(template_url) or "5d297ebc-b5e7-42b2-9e1c-bf01c7977983"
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
    ) -> str:
        app_id_json = json.dumps(cls._extract_app_id(allowed_studio_url))
        tr_init_json = json.dumps(bool(translate_thoughts))
        dark_init_json = json.dumps(bool(dark_theme))
        script = r"""
(() => {
  window.__GC_ALLOWED_APP_ID__ = window.__GC_ALLOWED_APP_ID__ || __GC_APP_ID_JSON__;
  window.__GC_TR_THOUGHTS__ = __GC_TR_INIT__;
  window.__GC_DARK_THEME__ = __GC_DARK_INIT__;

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

  if (!window.__GC_LOCKS_INSTALLED__) {
    window.__GC_LOCKS_INSTALLED__ = true;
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
    textarea[data-gc-ph="1"]::placeholder {
      direction: rtl !important;
      text-align: right !important;
      unicode-bidi: plaintext !important;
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
  const COMPOSER_SAFE_SEL = "textarea, [contenteditable=\"true\"], ms-stt-button, ms-add-media-menu, [data-test-id=\"send-message-button\"]";

  const hideComposerSuggestions = () => {
    document.querySelectorAll(
      "ms-suggested-prompts, ms-suggestion-chips, ms-prompt-suggestions, ms-composer-suggestions, ms-code-assistant-composer [class*=\"suggestion\"], ms-code-assistant-composer [class*=\"suggested\"]"
    ).forEach((el) => {
      if (!el.closest("[data-gc-welcome=\"1\"]") && !el.closest(TURN_EXCLUDE_SEL) && !el.querySelector(COMPOSER_SAFE_SEL)) {
        el.classList.add("gc-hide-el");
      }
    });

    const ta = document.querySelector("ms-code-assistant-chat textarea");
    if (!ta) return;
    const taRect = ta.getBoundingClientRect();
    if (taRect.width <= 0) return;

    const btns = Array.from(document.querySelectorAll("ms-code-assistant-chat button"));
    for (const btn of btns) {
      if (btn.classList.contains("gc-hide-el")) continue;
      if (btn.closest("[data-gc-welcome=\"1\"]")) continue;
      if (btn.closest(TURN_EXCLUDE_SEL)) continue;
      const r = btn.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      if (r.bottom > taRect.top + 8 || r.top < taRect.top - 150) continue;

      const txt = cleanNormTab(btn.innerText);
      const ic = Array.from(btn.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
        .map((i) => cleanNormTab(i.innerText))
        .join(" ");
      const isSuggestionBtn = (
        txt.includes("ai features") ||
        txt.startsWith("add ") ||
        txt.startsWith("animate ") ||
        ic.includes("lightbulb") ||
        ic.includes("tips_and_updates")
      );
      if (!isSuggestionBtn) continue;

      let row = btn.parentElement;
      for (let d = 0; d < 4 && row && row.parentElement; d++) {
        const p = row.parentElement;
        if (p.querySelector(COMPOSER_SAFE_SEL) || p.closest(TURN_EXCLUDE_SEL)) break;
        const pr = p.getBoundingClientRect();
        if (pr.height > 85 || pr.bottom > taRect.top + 6) break;
        row = p;
      }
      if (row && !row.querySelector(COMPOSER_SAFE_SEL) && !row.closest(TURN_EXCLUDE_SEL)) {
        row.classList.add("gc-hide-el");
      } else {
        btn.classList.add("gc-hide-el");
      }
    }
  };

  // 6. Thoughts & Task Checklist ONLY Hebrew translation
  const TR_CACHE = new Map();
  const ORIG_TEXT_MAP = new WeakMap();
  const TRACKED_NODES = new Set();
  const PENDING_TEXTS = new Set();
  const INFLIGHT_TEXTS = new Set();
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
    "[class*=\"tool-call\"]"
  ].join(", ");

  const NEVER_TR_SEL = [
    "pre", "code", ".inline-code", "kbd", "samp", "svg", "mat-icon", ".material-icons", ".material-symbols-outlined",
    "script", "style", "textarea", "input", "select", "[contenteditable=\"true\"]",
    "[class*=\"code-block\"]", "[class*=\"code-container\"]",
    ".command-output", ".command-preview", ".visually-hidden",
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
    const he = t.match(/[\u0590-\u05FF]/g);
    if (he && he.length >= 2) return false;
    const en = t.match(/[A-Za-z]/g);
    if (!en || en.length < 2) return false;
    if (/^gemini\s+[\w.-]+$/i.test(t)) return false;
    if (/^(image|remove file|copy|edit|delete|share|publish|versions|github|secrets|chat|integrations|default)$/i.test(t)) return false;
    if (/\.(png|jpe?g|webp|gif|svg|pdf|py|ts|tsx|js|jsx|html|css|json)$/i.test(t) && !t.includes(" ")) return false;
    if (instantHe(t)) return true;
    if (!t.includes(" ")) return false;
    if (/^(https?:\/\/|\/|[A-Za-z]:\\)/.test(t)) return false;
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
    const batch = [];
    for (const s of Array.from(PENDING_TEXTS)) {
      PENDING_TEXTS.delete(s);
      if (TR_CACHE.has(s) || INFLIGHT_TEXTS.has(s)) continue;
      INFLIGHT_TEXTS.add(s);
      batch.push(s);
      if (batch.length >= 35) break;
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
      }
    } catch (_) {
      for (const s of batch) INFLIGHT_TEXTS.delete(s);
    }
    if (PENDING_TEXTS.size) {
      flushTimer = setTimeout(flushTranslateQueue, 120);
    }
  };

  const scanAndTranslateThoughts = () => {
    if (!window.__GC_TR_THOUGHTS__) return;
    const root = document.querySelector("ms-code-assistant-chat");
    if (!root) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      const parent = node.parentElement;
      if (!parent || !isEligibleThoughtOrTaskNode(parent)) continue;
      const origSaved = ORIG_TEXT_MAP.get(node);
      const raw = origSaved !== undefined ? origSaved : (node.nodeValue || "");
      const trimmed = raw.trim();
      if (!shouldTranslateString(trimmed)) continue;

      if (origSaved === undefined) {
        ORIG_TEXT_MAP.set(node, raw);
        TRACKED_NODES.add(node);
      }
      const inst = instantHe(trimmed);
      if (inst) {
        TR_CACHE.set(trimmed, inst);
        if (node.nodeValue.trim() !== inst) applyTranslatedValue(node, trimmed, inst);
        continue;
      }
      if (TR_CACHE.has(trimmed)) {
        const tr = TR_CACHE.get(trimmed);
        if (tr && node.nodeValue.trim() !== tr) applyTranslatedValue(node, trimmed, tr);
        continue;
      }
      if (!INFLIGHT_TEXTS.has(trimmed)) {
        PENDING_TEXTS.add(trimmed);
      }
    }
    if (PENDING_TEXTS.size && !flushTimer) {
      flushTimer = setTimeout(flushTranslateQueue, 85);
    }
  };

  window.__gcOnThoughtTranslations = (reqId, mapObj) => {
    if (!mapObj || typeof mapObj !== "object") return;
    for (const [src, dst] of Object.entries(mapObj)) {
      INFLIGHT_TEXTS.delete(src);
      if (dst && typeof dst === "string") TR_CACHE.set(src, dst);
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
        if (!ta.value) {
          if (ta.style.direction !== "rtl") ta.style.direction = "rtl";
          if (ta.style.textAlign !== "right") ta.style.textAlign = "right";
        } else {
          if (ta.style.direction) ta.style.direction = "";
          if (ta.style.textAlign) ta.style.textAlign = "";
        }
      }
      const eds = document.querySelectorAll("[contenteditable=\x27true\x27][role=\x27textbox\x27]");
      for (const ed of eds) {
        if (!ed) continue;
        if (ed.hasAttribute("data-placeholder") && ed.getAttribute("data-placeholder") !== GC_CHAT_PLACEHOLDER) {
          ed.setAttribute("data-placeholder", GC_CHAT_PLACEHOLDER);
        }
        if (ed.hasAttribute("aria-placeholder") && ed.getAttribute("aria-placeholder") !== GC_CHAT_PLACEHOLDER) {
          ed.setAttribute("aria-placeholder", GC_CHAT_PLACEHOLDER);
        }
      }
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
      const ta = document.querySelector(
        "ms-code-assistant-composer textarea, ms-code-assistant-chat textarea, textarea[data-gc-ph=\x271\x27], textarea"
      );
      const ce = !ta ? document.querySelector("[contenteditable=\x27true\x27][role=\x27textbox\x27]") : null;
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
        ce.textContent = promptText;
        ce.dispatchEvent(new InputEvent("input", { bubbles: true, data: promptText, inputType: "insertText" }));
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
    const chatRoot = document.querySelector("ms-code-assistant-chat");
    if (!chatRoot) {
      const stray = document.getElementById("gc-newchat-welcome");
      if (stray) stray.remove();
      return;
    }

    const hasTurns = Boolean(chatRoot.querySelector(
      "ms-console-turn, ms-chat-turn, .turn-container .turn, .chat-turn-container, .user-prompt-container, .model-prompt-container, ms-console-assistant-response, [data-turn-role], [data-message-author-role]"
    ));

    if (hasTurns) {
      const existing = document.getElementById("gc-newchat-welcome");
      if (existing) existing.remove();
      chatRoot.querySelectorAll("[data-gc-welcome-host=\x271\x27]").forEach((el) => el.removeAttribute("data-gc-welcome-host"));
      chatRoot.querySelectorAll(".gc-welcome-hidden").forEach((el) => el.classList.remove("gc-welcome-hidden"));
      return;
    }

    const ta = chatRoot.querySelector("textarea, [contenteditable=\x27true\x27][role=\x27textbox\x27]");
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
    const zeroState = chatRoot.querySelector(".zero-state");
    if (zeroState && isSafeCandidate(zeroState) && !zeroState.querySelector(".header")) {
      welcomeBox = zeroState;
    }

    let headingEl = null;
    if (!welcomeBox) {
      for (const el of Array.from(chatRoot.querySelectorAll("p, h1, h2, h3, span, div"))) {
        if (!isSafeCandidate(el)) continue;
        const t = cleanNormTab(el.innerText);
        if (!t || t.length > 260) continue;
        if (t.includes("add new features") || t.includes("easily modify") || t.includes("suggestions below")) {
          headingEl = el;
        }
      }
      if (!headingEl && chipBtns.length === 0) return;
      const anchor = headingEl || chipBtns[0];
      welcomeBox = anchor;
      let cur = anchor.parentElement;
      for (let d = 0; d < 5 && cur && cur !== chatRoot && cur.tagName !== "MS-CODE-ASSISTANT-CHAT"; d++) {
        if (cur.classList.contains("chat-stage") || cur.classList.contains("container") || cur.classList.contains("output-container")) break;
        if (cur.querySelector(".header, ms-code-assistant-composer, textarea, [contenteditable=\x27true\x27][role=\x27textbox\x27]")) break;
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
      if (targetParent && !targetParent.querySelector("#gc-newchat-welcome")) {
        const old = document.getElementById("gc-newchat-welcome");
        if (old) old.remove();
        targetParent.insertBefore(createWelcomeElement(), headingEl || chipBtns[0]);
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
        )

    def _translate_thoughts_batch_bg(self, entry: dict[str, Any], req_id: str, texts: list[str]) -> None:
        if not texts:
            return
        from .chat_bridge import _instant_hebrew_header, _translate_en_to_he

        results: dict[str, str] = {}
        for item in texts[:40]:
            src = str(item or "").strip()
            if not src:
                continue
            with self._tr_lock:
                cached = self._tr_cache.get(src)
            if cached is None:
                inst = _instant_hebrew_header(src)
                cached = inst if inst is not None else _translate_en_to_he(src)
                with self._tr_lock:
                    if len(self._tr_cache) > 2500:
                        self._tr_cache.clear()
                    self._tr_cache[src] = cached
            if cached:
                results[src] = cached

        if not results:
            return
        wv = entry.get("wv")
        main_native = getattr(self._window, "native", None) if self._window is not None else None
        if wv is None or main_native is None or not entry.get("ready"):
            return
        js = f"window.__gcOnThoughtTranslations && window.__gcOnThoughtTranslations({json.dumps(req_id)}, {json.dumps(results, ensure_ascii=False)});"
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

    def start_window_resize(self, edge: str = "") -> dict[str, Any]:
        if sys.platform != "win32" or self._window is None:
            return {"success": False}
        edge_clean = str(edge or "").strip().lower()
        valid_edges = {"left", "right", "top", "top-left", "top-right", "bottom", "bottom-left", "bottom-right"}
        if edge_clean not in valid_edges:
            return {"success": False}

        with self._resize_lock:
            if self._resize_active:
                return {"success": True, "busy": True}
            self._resize_active = True

        try:
            import ctypes
            from System import Action  # type: ignore
            from System.Drawing import Rectangle  # type: ignore
            from System.Windows.Forms import FormWindowState  # type: ignore

            native = getattr(self._window, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                self._resize_active = False
                return {"success": False}

            class _POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            u32 = ctypes.windll.user32
            pt0 = _POINT()
            u32.GetCursorPos(ctypes.byref(pt0))
            cx0, cy0 = int(pt0.x), int(pt0.y)

            state_box: dict[str, Any] = {"ok": False}
            ready_ev = threading.Event()

            def _read_initial() -> None:
                try:
                    if not getattr(native, "IsDisposed", False) and native.WindowState != FormWindowState.Maximized:
                        b = native.Bounds
                        sc_factor = float(getattr(native, "_scale", 1) or 1)
                        state_box.update({
                            "ok": True,
                            "x": int(b.X),
                            "y": int(b.Y),
                            "w": int(b.Width),
                            "h": int(b.Height),
                            "scale": sc_factor,
                        })
                except Exception:
                    pass
                finally:
                    ready_ev.set()

            if getattr(native, "InvokeRequired", False):
                native.BeginInvoke(Action(_read_initial))
                ready_ev.wait(timeout=0.5)
            else:
                _read_initial()

            if not state_box.get("ok"):
                self._resize_active = False
                return {"success": False}

            x0, y0, w0, h0 = state_box["x"], state_box["y"], state_box["w"], state_box["h"]
            scale = max(1.0, float(state_box.get("scale") or 1.0))
            min_w = max(340, int(round(340 * scale)))
            min_h = max(300, int(round(300 * scale)))

            def _drag_loop() -> None:
                last_rect = (x0, y0, w0, h0)
                ui_pending = {"flag": False, "rect": last_rect}
                pt = _POINT()
                deadline = time.time() + 30.0
                try:
                    while time.time() < deadline:
                        if getattr(native, "IsDisposed", False):
                            break
                        if (u32.GetAsyncKeyState(0x01) & 0x8000) == 0:
                            break
                        u32.GetCursorPos(ctypes.byref(pt))
                        dx = int(pt.x) - cx0
                        dy = int(pt.y) - cy0
                        nx, ny, nw, nh = x0, y0, w0, h0
                        if "right" in edge_clean:
                            nw = max(min_w, w0 + dx)
                        if "left" in edge_clean:
                            nw = max(min_w, w0 - dx)
                            nx = x0 + (w0 - nw)
                        if "bottom" in edge_clean:
                            nh = max(min_h, h0 + dy)
                        if "top" in edge_clean:
                            nh = max(min_h, h0 - dy)
                            ny = y0 + (h0 - nh)

                        rect = (nx, ny, nw, nh)
                        if rect != last_rect:
                            last_rect = rect
                            ui_pending["rect"] = rect
                            if not ui_pending["flag"]:
                                ui_pending["flag"] = True

                                def _apply_bounds() -> None:
                                    try:
                                        rx, ry, rw, rh = ui_pending["rect"]
                                        if not getattr(native, "IsDisposed", False):
                                            native.Bounds = Rectangle(rx, ry, rw, rh)
                                    except Exception:
                                        pass
                                    finally:
                                        ui_pending["flag"] = False

                                try:
                                    native.BeginInvoke(Action(_apply_bounds))
                                except Exception:
                                    ui_pending["flag"] = False
                        time.sleep(0.012)
                finally:
                    with self._resize_lock:
                        self._resize_active = False
                    try:
                        self._sync_chat_bounds()
                    except Exception:
                        pass
                    self._eval_main_js_async("window.syncDockedChatRect && window.syncDockedChatRect(true);")

            threading.Thread(target=_drag_loop, daemon=True, name="win-edge-resize").start()
            return {"success": True}
        except Exception as exc:
            with self._resize_lock:
                self._resize_active = False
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
                ctrl.EnsureCoreWebView2Async(None)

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
                                wv.EnsureCoreWebView2Async(None)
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

        with self._split_lock:
            self._split_docked = False
            split_entries = list(self._split_views.values())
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
        )
        time.sleep(0.55)
    except Exception:
        pass


def main() -> int:
    multiprocessing.freeze_support()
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
