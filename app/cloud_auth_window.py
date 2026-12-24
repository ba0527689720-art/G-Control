# -*- coding: utf-8 -*-
"""Standalone Google Auth / Account Browser window helper (supports headless server mode)."""

from __future__ import annotations

import argparse
import sys
import threading
import time

import requests
import webview  # type: ignore

from .cloud_relay import normalize_server_url, watch_account_switch, watch_webview_auth
from .config import configure_system_ssl, load_config, resolve_app_asset

configure_system_ssl()


def _bring_to_front_win32(win) -> None:
    if sys.platform != "win32":
        return
    try:
        win.show()
        win.restore()
    except Exception:
        pass
    try:
        import ctypes
        native = getattr(win, "native", None)
        if native is not None:
            hwnd = int(native.Handle.ToInt64())
            u32 = ctypes.windll.user32
            u32.ShowWindow(hwnd, 9)
            u32.BringWindowToTop(hwnd)
            u32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _apply_auth_win_icon(win, base_dir=None) -> None:
    if sys.platform != "win32" or win is None:
        return
    try:
        ico_path = resolve_app_asset("robot_icon.ico", base_dir)
        if not ico_path.exists():
            return
        native = getattr(win, "native", None)
        if native is None:
            return
        from System import Action  # type: ignore
        from System.Drawing import Icon  # type: ignore

        def _set() -> None:
            try:
                if not getattr(native, "IsDisposed", False):
                    native.Icon = Icon(str(ico_path))
                    native.ShowIcon = True
            except Exception:
                pass

        if getattr(native, "InvokeRequired", False):
            native.BeginInvoke(Action(_set))
        else:
            _set()
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Control Cloud Auth Window")
    parser.add_argument("--server-url", default="")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--pin", default="")
    parser.add_argument("--mode", choices=["auth", "manage", "switch", "logout", "login"], default="auth")
    parser.add_argument("--profile-dir", default="")
    parser.add_argument("--target-url", default="")
    parser.add_argument("--account-id", default="")
    args = parser.parse_args()

    cfg = load_config(port_override=args.port)
    storage_dir = str(args.profile_dir or "").strip() or str(cfg.webview_profile_dir)
    origin = normalize_server_url(args.server_url)
    if args.mode == "auth" and not origin:
        return 1

    if args.mode == "logout":
        win = webview.create_window(
            "התנתקות מחשבון גוגל - Gemini Control",
            url="https://accounts.google.com/Logout",
            width=460,
            height=560,
            resizable=True,
            on_top=True,
            background_color="#070B1E",
        )
        def _logout_runner() -> None:
            time.sleep(1.5)
            try:
                win.clear_cookies()
            except Exception:
                pass
            try:
                win.destroy()
            except Exception:
                pass
        webview.start(
            _logout_runner,
            debug=False,
            private_mode=False,
            storage_path=storage_dir,
        )
        return 0

    if args.mode == "login":
        title = "התחברות לחשבון גוגל - Gemini Control"
        url = str(args.target_url or "").strip() or "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Faistudio.google.com%2F"
        width, height = 480, 660
    elif args.mode == "manage":
        title = "ניהול חשבונות גוגל - Gemini Control"
        url = "https://accounts.google.com/AccountChooser"
        width, height = 480, 660
    elif args.mode == "switch":
        title = "החלפת חשבון גוגל - Gemini Control"
        url = "https://accounts.google.com/AccountChooser?continue=https%3A%2F%2Faistudio.google.com%2F"
        width, height = 480, 660
    else:
        title = "אימות חשבון גוגל לחיבור ישיר - Gemini Control"
        url = f"{origin}/api/health"
        width, height = 480, 660

    win = webview.create_window(
        title,
        url=url,
        width=width,
        height=height,
        resizable=True,
        text_select=True,
        hidden=False,
        focus=True,
        on_top=True,
        background_color="#FFFFFF",
    )

    def _on_success(norm_origin: str, cookie_header: str) -> None:
        try:
            requests.post(
                f"http://127.0.0.1:{cfg.port}/ui/cloud",
                json={
                    "action": "apply_cookies",
                    "account_id": args.account_id,
                    "server_url": norm_origin,
                    "cookie_header": cookie_header,
                    "pin": args.pin or cfg.cloud_pin,
                    "auto_connect": True,
                },
                headers={"X-UI-Client": "1"},
                timeout=10,
            )
        except Exception:
            pass

    def _runner() -> None:
        time.sleep(0.25)
        _apply_auth_win_icon(win, cfg.base_dir)
        _bring_to_front_win32(win)
        if args.mode == "login":
            time.sleep(0.6)
            try:
                win.on_top = False
            except Exception:
                pass
            return
        if args.mode == "manage":
            return
        if args.mode == "switch":
            watch_account_switch(win, origin, _on_success)
            return
        watch_webview_auth(win, origin, _on_success)

    webview.start(
        _runner,
        debug=False,
        private_mode=False,
        storage_path=storage_dir,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
