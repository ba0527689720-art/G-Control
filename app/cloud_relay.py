# -*- coding: utf-8 -*-
"""Direct Cloud Relay client (WebSocket + HTTP Poll fallback + Cookie Vault) for cua-control-server."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import struct
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import requests

from .config import ServerConfig, configure_system_ssl
from .image_opt import optimize_screenshot_bytes

configure_system_ssl()

BINARY_MAGIC = b"CUAB"


def encode_cuab_frame(header_obj: dict[str, Any], payload: bytes = b"") -> bytes:
    hdr_bytes = json.dumps(header_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return BINARY_MAGIC + struct.pack(">I", len(hdr_bytes)) + hdr_bytes + payload


def _extract_binary_result(res: Any, action: str = "") -> tuple[Any, bytes | None, dict[str, Any] | None]:
    """Extract large screenshot or media bytes from an action result for binary CUAB framing."""
    if not isinstance(res, dict):
        return res, None, None

    b64 = res.get("screenshotBase64") or res.get("screenshot")
    file_path = res.get("screenshot_file_path")
    images = res.get("images") if isinstance(res.get("images"), list) else None
    mime_type = "image/png"
    if images and isinstance(images[0], dict):
        mime_type = str(images[0].get("mime_type") or mime_type)
        if not b64:
            b64 = images[0].get("data_base64")

    raw_bytes: bytes | None = None
    if isinstance(file_path, str) and file_path.strip():
        try:
            p = Path(file_path)
            if p.is_file():
                raw_bytes = p.read_bytes()
        except Exception:
            raw_bytes = None
    if raw_bytes is None and isinstance(b64, str) and len(b64) > 128:
        try:
            raw_bytes = base64.b64decode(b64)
        except Exception:
            raw_bytes = None

    if raw_bytes:
        raw_bytes, mime_type = optimize_screenshot_bytes(
            raw_bytes,
            mime_type=mime_type,
            action=action,
        )
        clean_res = {k: v for k, v in res.items() if k not in ("screenshot", "screenshotBase64", "images")}
        return clean_res, raw_bytes, {"kind": "screenshot", "mimeType": mime_type}

    if res.get("is_media") and isinstance(res.get("mediaBase64"), str) and res.get("mediaBase64"):
        try:
            m_bytes = base64.b64decode(res["mediaBase64"])
            if m_bytes:
                clean_res = {k: v for k, v in res.items() if k != "mediaBase64"}
                meta = {
                    "kind": "media",
                    "extension": str(res.get("extension") or ""),
                    "filename": str(res.get("filename") or ""),
                    "mimeType": str(res.get("mimeType") or "application/octet-stream"),
                    "mediaKind": str(res.get("mediaKind") or "media"),
                }
                return clean_res, m_bytes, meta
        except Exception:
            pass

    return res, None, None


def normalize_server_url(raw: str | None) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    if txt.startswith("wss://"):
        txt = "https://" + txt[6:]
    elif txt.startswith("ws://"):
        txt = "http://" + txt[5:]
    elif not txt.startswith("http://") and not txt.startswith("https://"):
        lower = txt.lower()
        scheme = "http://" if (lower.startswith("localhost") or lower.startswith("127.0.0.1")) else "https://"
        txt = scheme + txt
    parsed = urllib.parse.urlparse(txt)
    if not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


def ws_url_for(origin: str) -> str:
    norm = normalize_server_url(origin)
    if norm.startswith("https://"):
        return "wss://" + norm[8:] + "/ws/relay"
    if norm.startswith("http://"):
        return "ws://" + norm[7:] + "/ws/relay"
    return norm + "/ws/relay"


def extract_cookie_header_from_webview(cookies_obj: Any) -> str:
    """Convert list[SimpleCookie] returned by pywebview Window.get_cookies() to a Cookie header string."""
    jar: dict[str, str] = {}
    if not cookies_obj:
        return ""
    items = cookies_obj if isinstance(cookies_obj, (list, tuple)) else [cookies_obj]
    for entry in items:
        if entry is None:
            continue
        if isinstance(entry, dict):
            name = entry.get("name")
            val = entry.get("value")
            if name and val is not None:
                jar[str(name)] = str(val)
            else:
                for k, v in entry.items():
                    if hasattr(v, "value"):
                        jar[str(k)] = str(v.value)
                    elif v is not None:
                        jar[str(k)] = str(v)
        elif hasattr(entry, "items"):
            for k, morsel in entry.items():
                val = getattr(morsel, "value", morsel)
                if k and val is not None:
                    jar[str(k)] = str(val)
        elif isinstance(entry, str) and "=" in entry:
            for part in entry.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    if k.strip():
                        jar[k.strip()] = v.strip()
    return "; ".join(f"{k}={v}" for k, v in jar.items())


class CloudCookieStore:
    """Thread-safe local persistence for per-origin Cloud auth cookies."""

    def __init__(self, auth_file: Path):
        self.auth_file = Path(auth_file)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"origins": {}}
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self.auth_file.exists():
                self._data = {"origins": {}}
                return
            try:
                raw = json.loads(self.auth_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("origins"), dict):
                    self._data = raw
                else:
                    self._data = {"origins": {}}
            except Exception:
                self._data = {"origins": {}}

    def _save(self) -> None:
        with self._lock:
            self.auth_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.auth_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.auth_file)
            if os.name != "nt":
                try:
                    os.chmod(self.auth_file, 0o600)
                except Exception:
                    pass

    def get(self, origin: str) -> str:
        norm = normalize_server_url(origin)
        if not norm:
            return ""
        with self._lock:
            entry = self._data.get("origins", {}).get(norm)
            if isinstance(entry, dict):
                return str(entry.get("cookie_header") or "")
            return ""

    def set(self, origin: str, cookie_header: str) -> None:
        norm = normalize_server_url(origin)
        if not norm:
            return
        with self._lock:
            origins = self._data.setdefault("origins", {})
            origins[norm] = {
                "cookie_header": str(cookie_header or "").strip(),
                "updated_at": time.time(),
            }
            self._save()

    def clear(self, origin: str | None = None) -> None:
        with self._lock:
            if origin:
                norm = normalize_server_url(origin)
                self._data.get("origins", {}).pop(norm, None)
            else:
                self._data["origins"] = {}
            self._save()

    def has_cookies(self, origin: str) -> bool:
        return bool(self.get(origin))


def probe_server_health(origin: str, cookie_header: str = "", timeout: float = 6.0) -> dict[str, Any]:
    """Probe Cloud /api/health to detect reachability vs Google AI Studio auth redirect."""
    norm = normalize_server_url(origin)
    if not norm:
        return {"reachable": False, "auth_ok": False, "needs_auth": False, "error": "כתובת שרת חסרה"}

    headers: dict[str, str] = {"User-Agent": "cua-control-server/1.0"}
    if cookie_header:
        headers["Cookie"] = cookie_header

    try:
        resp = requests.get(
            f"{norm}/api/health",
            headers=headers,
            allow_redirects=False,
            timeout=max(2.0, float(timeout)),
        )
    except Exception as exc:
        return {
            "reachable": False,
            "auth_ok": False,
            "needs_auth": False,
            "error": f"לא ניתן להגיע לשרת: {exc}",
        }

    loc = str(resp.headers.get("location") or resp.headers.get("Location") or "")
    body_head = (resp.text or "")[:1200]

    if resp.status_code in (301, 302, 303, 307, 308):
        if any(k in loc.lower() for k in ("__cookie_check", "applet-auth-bridge", "accounts.google", "aistudio.google")):
            return {
                "reachable": True,
                "auth_ok": False,
                "needs_auth": True,
                "reason": "google_auth_required",
                "redirect": loc,
            }
        return {
            "reachable": True,
            "auth_ok": False,
            "needs_auth": True,
            "reason": f"redirect_{resp.status_code}",
            "redirect": loc,
        }

    if resp.status_code in (401, 403):
        return {
            "reachable": True,
            "auth_ok": False,
            "needs_auth": True,
            "reason": f"http_{resp.status_code}",
        }

    if resp.status_code == 200:
        if "AUTH_FLOW_TEST_COOKIE_NAME" in body_head or "__cookie_check" in body_head:
            return {
                "reachable": True,
                "auth_ok": False,
                "needs_auth": True,
                "reason": "cookie_check_gate",
            }
        try:
            data = resp.json()
            if isinstance(data, dict) and data.get("status") == "ok":
                return {
                    "reachable": True,
                    "auth_ok": True,
                    "needs_auth": False,
                    "health": data,
                }
        except Exception:
            pass
        return {
            "reachable": False,
            "auth_ok": False,
            "needs_auth": False,
            "error": "תגובה לא מזוהה מהשרת (לא API של Gemini Control)",
        }

    return {
        "reachable": False,
        "auth_ok": False,
        "needs_auth": False,
        "error": f"השרת החזיר קוד HTTP {resp.status_code}",
    }


def _attach_window_closed_event(window: Any) -> threading.Event:
    closed_ev = threading.Event()
    try:
        ev = getattr(getattr(window, "events", None), "closed", None)
        if ev is not None:
            ev += lambda *_: closed_ev.set()
    except Exception:
        pass
    return closed_ev


def _safe_destroy_window(window: Any) -> None:
    if window is None:
        return
    if sys.platform == "win32":
        try:
            native = getattr(window, "native", None)
            if native is not None and not getattr(native, "IsDisposed", False):
                from System import Action  # type: ignore

                def _close_ui() -> None:
                    try:
                        if not getattr(native, "IsDisposed", False):
                            native.Close()
                    except Exception:
                        pass

                if getattr(native, "InvokeRequired", False):
                    native.BeginInvoke(Action(_close_ui))
                else:
                    _close_ui()
                time.sleep(0.15)
                if not getattr(native, "IsDisposed", False):
                    try:
                        window.destroy()
                    except Exception:
                        pass
                return
        except Exception:
            pass
    try:
        window.destroy()
    except Exception:
        pass


def _auth_dbg(msg: str) -> None:
    try:
        log_dir = Path(os.environ.get("LOCALAPPDATA", "")) / "GeminiControl" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "cloud_auth_debug.log"
        if log_file.exists() and log_file.stat().st_size > 262144:
            log_file.write_text("", encoding="utf-8")
        with log_file.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def _safe_get_webview_cookies(
    window: Any,
    query_url: str = "",
    *,
    timeout: float = 2.5,
    closed_ev: threading.Event | None = None,
) -> Any:
    if window is None or (closed_ev is not None and closed_ev.is_set()):
        return None
    if sys.platform != "win32":
        try:
            return window.get_cookies()
        except Exception:
            return None
    try:
        native = getattr(window, "native", None)
        if native is None or getattr(native, "IsDisposed", False):
            _auth_dbg("wv2_skip_disposed")
            return None
        if not getattr(native, "InvokeRequired", False):
            _auth_dbg(f"wv2_skip_no_invoke handle={getattr(native, 'IsHandleCreated', None)}")
            return None
        from System import Action  # type: ignore
        from System.Threading.Tasks import Task, TaskScheduler  # type: ignore

        target = str(query_url or "").strip()
        host = (urllib.parse.urlparse(target).hostname or "").lower()

        def _query_cm(uri_arg: str) -> list[dict[str, str]]:
            done_ev = threading.Event()
            holder: dict[str, Any] = {"cookies": [], "err": ""}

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
                        holder["err"] = "cm_none"
                        done_ev.set()
                        return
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
                                dom = str(getattr(c, "Domain", "") or "").lstrip(".").lower()
                                if uri_arg == "" and host and dom and not (host == dom or host.endswith("." + dom)):
                                    continue
                                if n:
                                    out.append({"name": n, "value": v})
                            holder["cookies"] = out
                        except Exception as exc:
                            holder["err"] = f"parse:{exc}"
                        finally:
                            done_ev.set()

                    def _on_cookies(t: Any) -> None:
                        try:
                            exc_t = getattr(t, "Exception", None)
                            if exc_t is not None:
                                holder["err"] = f"task_exc:{exc_t}"
                                done_ev.set()
                                return
                            res = getattr(t, "Result", None)
                            if res is None:
                                try:
                                    prop = t.GetType().GetProperty("Result")
                                    if prop is not None:
                                        res = prop.GetValue(t, None)
                                except Exception as exc_r:
                                    holder["err"] = f"reflect:{exc_r}"
                            raw_list = list(res) if res is not None else []
                            if getattr(native, "IsDisposed", False):
                                done_ev.set()
                                return
                            if getattr(native, "InvokeRequired", False):
                                native.BeginInvoke(Action(lambda: _parse_on_ui(raw_list)))
                            else:
                                _parse_on_ui(raw_list)
                        except Exception as exc:
                            holder["err"] = f"on_cookies:{exc}"
                            done_ev.set()

                    task = cm.GetCookiesAsync(uri_arg)
                    cb = Action[Task](_on_cookies)
                    if ui_sched is not None:
                        task.ContinueWith(cb, ui_sched)
                    else:
                        task.ContinueWith(cb)
                except Exception as exc:
                    holder["err"] = f"start_get:{exc}"
                    done_ev.set()

            native.BeginInvoke(Action(_start_get))
            end_ts = time.time() + max(0.2, timeout)
            while not done_ev.is_set():
                if closed_ev is not None and closed_ev.is_set():
                    return []
                rem = end_ts - time.time()
                if rem <= 0:
                    holder["err"] = holder["err"] or "timeout"
                    break
                done_ev.wait(timeout=min(0.15, rem))
            if holder["err"]:
                _auth_dbg(f"wv2_err uri={uri_arg!r} err={holder['err']}")
            else:
                _auth_dbg(f"wv2_ok uri={uri_arg!r} count={len(holder['cookies'])}")
            return holder["cookies"]

        res = _query_cm(target)
        if not res and target:
            res = _query_cm("")
        return res
    except Exception as exc:
        _auth_dbg(f"wv2_outer={exc}")
        return None


def watch_webview_auth(
    window: Any,
    origin: str,
    on_success: Callable[[str, str], None],
    *,
    timeout_sec: float = 180.0,
    on_timeout: Callable[[], None] | None = None,
) -> None:
    """Poll a pywebview login popup until it lands back on origin with valid session cookies."""
    norm = normalize_server_url(origin)
    deadline = time.time() + timeout_sec
    last_cookie_sig = ""
    last_probe_ts = 0.0
    last_logged_url = ""
    closed_ev = _attach_window_closed_event(window)
    _auth_dbg(f"watch_start origin={norm}")

    while time.time() < deadline:
        if closed_ev.wait(timeout=0.45):
            _auth_dbg("watch_closed_ev")
            return
        try:
            current_url = str(window.get_current_url() or "").strip()
        except Exception as exc:
            _auth_dbg(f"get_current_url_exc={exc}")
            return

        lower = current_url.lower()
        if current_url != last_logged_url:
            last_logged_url = current_url
            _auth_dbg(f"url={current_url[:160]}")
        if not lower.startswith(norm.lower()):
            continue
        if "__cookie_check" in lower or "auth-bridge" in lower or "accounts.google" in lower:
            continue

        if closed_ev.wait(timeout=0.25):
            return
        cookies_raw = _safe_get_webview_cookies(window, norm, timeout=2.5, closed_ev=closed_ev)
        if closed_ev.is_set():
            return

        cookie_header = extract_cookie_header_from_webview(cookies_raw)
        now_ts = time.time()
        if cookie_header and (cookie_header != last_cookie_sig or (now_ts - last_probe_ts) >= 2.0):
            last_cookie_sig = cookie_header
            last_probe_ts = now_ts
            probe = probe_server_health(norm, cookie_header)
            _auth_dbg(f"probe_cookies names={[c.split('=',1)[0] for c in cookie_header.split('; ')]} res={probe}")
            if probe.get("auth_ok"):
                try:
                    on_success(norm, cookie_header)
                finally:
                    _safe_destroy_window(window)
                return
        elif not cookie_header and (now_ts - last_probe_ts) >= 2.0:
            last_probe_ts = now_ts
            probe = probe_server_health(norm, "")
            _auth_dbg(f"probe_empty res={probe}")
            if probe.get("auth_ok"):
                try:
                    on_success(norm, "")
                finally:
                    _safe_destroy_window(window)
                return

    _auth_dbg("watch_timeout")
    if on_timeout:
        on_timeout()


def watch_account_switch(
    window: Any,
    origin: str,
    on_success: Callable[[str, str], None],
    *,
    timeout_sec: float = 240.0,
    on_timeout: Callable[[], None] | None = None,
) -> None:
    """Wait for user to pick/sign into a Google account in AccountChooser, then complete Cloud auth if origin is set."""
    norm = normalize_server_url(origin)
    deadline = time.time() + timeout_sec
    switched_to_aistudio = False
    closed_ev = _attach_window_closed_event(window)

    while time.time() < deadline:
        if closed_ev.wait(timeout=0.45):
            return
        try:
            current_url = str(window.get_current_url() or "")
        except Exception:
            return

        lower = current_url.lower()
        if "accounts.google" in lower:
            continue

        if not switched_to_aistudio and ("aistudio.google.com" in lower or "myaccount.google.com" in lower):
            switched_to_aistudio = True
            if closed_ev.wait(timeout=0.6):
                return
            if not norm:
                _safe_destroy_window(window)
                return
            try:
                window.load_url(f"{norm}/api/health")
            except Exception:
                return
            watch_webview_auth(window, norm, on_success, timeout_sec=max(30.0, deadline - time.time()), on_timeout=on_timeout)
            return

        if norm and current_url.startswith(norm):
            watch_webview_auth(window, norm, on_success, timeout_sec=max(30.0, deadline - time.time()), on_timeout=on_timeout)
            return

    if on_timeout:
        on_timeout()


class CloudRelayManager:
    """Persistent background WebSocket + HTTP-poll bridge from cua-control-server to Cloud /ws/relay."""

    def __init__(
        self,
        cfg: ServerConfig,
        execute_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
        pc_info_fn: Callable[[], dict[str, Any]],
        log_fn: Callable[[str], None],
        on_connected_fn: Callable[[str], None] | None = None,
        on_binary_capability_fn: Callable[[str, bool | None], None] | None = None,
    ):
        self.cfg = cfg
        self._execute_fn = execute_fn
        self._pc_info_fn = pc_info_fn
        self._log = log_fn
        self._on_connected_fn = on_connected_fn
        self._on_binary_capability_fn = on_binary_capability_fn
        self.cookie_store = CloudCookieStore(cfg.cloud_auth_file)
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="cloud-act")

        self._lock = threading.RLock()
        self._gen = 0
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._reg_event = threading.Event()

        self.server_url: str = normalize_server_url(cfg.cloud_server_url)
        self.pin: str = str(cfg.cloud_pin or "").strip()
        self.auto_connect: bool = bool(cfg.cloud_auto_connect)

        self.status: str = "disconnected"  # disconnected | connecting | needs_auth | connected | error
        self.transport: str = "none"       # none | websocket | http_poll
        self.last_error: str = ""
        self.session_id: str | None = None
        self.last_connected_at: float | None = None
        self.last_ping_at: float | None = None
        self.commands_executed: int = 0

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "server_url": self.server_url,
                "pin": self.pin,
                "auto_connect": self.auto_connect,
                "status": self.status,
                "connected": self.status == "connected",
                "needs_auth": self.status == "needs_auth",
                "transport": self.transport,
                "last_error": self.last_error,
                "session_id": self.session_id,
                "has_auth_cookies": self.cookie_store.has_cookies(self.server_url) if self.server_url else False,
                "last_connected_at": self.last_connected_at,
                "last_ping_at": self.last_ping_at,
                "commands_executed": self.commands_executed,
            }

    def stop_sync(self) -> None:
        with self._lock:
            self._gen += 1
            ev = self._stop_event
            th = self._thread
            self._stop_event = None
            self._thread = None
            self.transport = "none"
            if self.status in ("connecting", "connected"):
                self.status = "disconnected"
        if ev is not None:
            ev.set()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)

    def disconnect(self) -> dict[str, Any]:
        self.stop_sync()
        with self._lock:
            self.status = "disconnected"
            self.last_error = ""
            self.session_id = None
        self._log("חיבור ישיר לענן נותק")
        return {"success": True, **self.get_status()}

    def clear_auth(self, server_url: str | None = None) -> dict[str, Any]:
        target = normalize_server_url(server_url or self.server_url)
        self.cookie_store.clear(target or None)
        self.stop_sync()
        with self._lock:
            self.status = "disconnected"
            self.last_error = ""
        self._log("אישורי ההתחברות השמורים לענן נוקו")
        return {"success": True, **self.get_status()}

    def clear_webview_profile_cookies_fallback(self, profile_dir_override: Path | str | None = None) -> None:
        """Best-effort cookie DB removal when no live pywebview window is available."""
        profile_dir = Path(profile_dir_override).resolve() if profile_dir_override else Path(self.cfg.webview_profile_dir)
        if not profile_dir.exists():
            return
        for cand in (
            profile_dir / "EBWebView" / "Default" / "Network" / "Cookies",
            profile_dir / "EBWebView" / "Default" / "Network" / "Cookies-journal",
            profile_dir / "EBWebView" / "Default" / "Cookies",
        ):
            try:
                if cand.exists():
                    cand.unlink()
            except Exception:
                pass

    def apply_auth_cookies(
        self,
        server_url: str,
        cookie_header: str,
        *,
        pin: str | None = None,
        auto_connect: bool = True,
    ) -> dict[str, Any]:
        origin = normalize_server_url(server_url or self.server_url)
        if not origin:
            return {"success": False, "error": "חסרה כתובת שרת"}

        probe = probe_server_health(origin, cookie_header)
        if not probe.get("auth_ok"):
            return {
                "success": False,
                "error": probe.get("error") or "האימות טרם הושלם או שהעוגיות אינן תקפות",
                "needs_auth": bool(probe.get("needs_auth")),
            }

        self.cookie_store.set(origin, cookie_header)
        self._log(f"אישורי ההתחברות לענן נשמרו בהצלחה עבור {origin}")
        use_pin = str(pin if pin is not None else self.pin).strip()
        if auto_connect:
            return self.connect(origin, use_pin, wait_sec=2.5)
        return {"success": True, **self.get_status()}

    def connect(
        self,
        server_url: str | None = None,
        pin: str | None = None,
        *,
        wait_sec: float = 2.5,
    ) -> dict[str, Any]:
        origin = normalize_server_url(server_url if server_url is not None else self.server_url)
        clean_pin = str(pin if pin is not None else self.pin).strip()

        if not origin:
            with self._lock:
                self.status = "error"
                self.last_error = "יש להזין כתובת שרת תקינה"
            return {"success": False, **self.get_status(), "error": self.last_error}

        # Direct Google-authenticated cloud connection (no PIN required)

        self.stop_sync()

        with self._lock:
            self.server_url = origin
            self.pin = clean_pin
            self.last_error = ""
            self.session_id = None
            self.status = "connecting"

        connecting_since = time.time()
        cookie_header = self.cookie_store.get(origin)
        probe = probe_server_health(origin, cookie_header, timeout=5.0)

        if probe.get("needs_auth"):
            with self._lock:
                self.status = "needs_auth"
                self.transport = "none"
                self.last_error = "נדרש אימות חד-פעמי מול חשבון גוגל"
            self._log(f"נדרש אישור התחברות גוגל עבור {origin}")
            return {"success": True, **self.get_status()}

        if not probe.get("reachable"):
            err = str(probe.get("error") or "השרת אינו זמין כרגע")
            with self._lock:
                self.status = "connecting"
                self.transport = "none"
                self.last_error = f"{err} — מבצע ניסיון חיבור חוזר..."
            self._log(f"השרת לא זמין כרגע ({err}) — מבצע ניסיון חוזר אחד")

        stop_ev = threading.Event()
        self._reg_event.clear()
        with self._lock:
            gen = self._gen + 1
            self._gen = gen
            self._stop_event = stop_ev
            th = threading.Thread(
                target=self._worker_entry,
                args=(gen, origin, clean_pin, stop_ev, connecting_since),
                daemon=True,
                name=f"cloud-relay-{gen}",
            )
            self._thread = th
        th.start()

        if wait_sec > 0:
            self._reg_event.wait(timeout=min(wait_sec, 6.0))

        return {"success": self.status != "error", **self.get_status()}

    def maybe_auto_connect(self) -> None:
        if self.auto_connect and self.server_url:
            def _bg():
                time.sleep(0.6)
                self.connect(self.server_url, self.pin, wait_sec=0.0)
            threading.Thread(target=_bg, daemon=True, name="cloud-autoconnect").start()

    def _worker_entry(self, gen: int, origin: str, pin: str, stop_ev: threading.Event, connecting_since: float | None = None) -> None:
        max_connect_sec = 18.0
        conn_started = float(connecting_since or time.time())
        retry_used = False
        last_cycle_ts = time.time()
        while not stop_ev.is_set():
            now_ts = time.time()
            # If PC woke from sleep/hibernate or long freeze, allow fresh retry budget
            if (now_ts - last_cycle_ts) > 25.0:
                conn_started = now_ts
                retry_used = False
                self._log("זוהתה התעוררות או נתק ממושך — יוזם התחברות מחדש לשרת הענן...")
            last_cycle_ts = now_ts

            with self._lock:
                if gen != self._gen:
                    return
                self.status = "connecting"
                self.transport = "none"

            remaining = max(3.5, max_connect_sec - (time.time() - conn_started))
            fatal, had_session = self._run_single_cycle(gen, origin, pin, stop_ev, remaining_sec=remaining)
            if fatal or stop_ev.is_set():
                return
            with self._lock:
                if gen != self._gen:
                    return

            if had_session:
                conn_started = time.time()
                retry_used = False
                with self._lock:
                    if gen == self._gen:
                        self.status = "connecting"
                        self.transport = "none"
                        self.last_error = "החיבור לענן נותק — מנסה להתחבר מחדש..."
                self._log("החיבור לענן נותק — המחשב יוזם התחברות מחדש אוטומטית")
                stop_ev.wait(timeout=0.4)
                continue

            elapsed = time.time() - conn_started
            if not retry_used and elapsed < 15.0:
                retry_used = True
                with self._lock:
                    if gen == self._gen:
                        self.status = "connecting"
                        self.transport = "none"
                        self.last_error = "החיבור מתעכב — מבצע ניסיון חוזר אחד..."
                stop_ev.wait(timeout=1.2)
                continue

            with self._lock:
                if gen == self._gen:
                    self.status = "disconnected"
                    self.transport = "none"
                    self.last_error = "החיבור לענן לא צלח בזמן שהוקצב — לחץ לחיבור מחדש"
            self._reg_event.set()
            self._log("החיבור לענן לא הצליח לאחר ניסיון חוזר (Timeout) — הסטטוס הועבר ללא מחובר")
            return

    def _run_single_cycle(self, gen: int, origin: str, pin: str, stop_ev: threading.Event, remaining_sec: float = 12.0) -> tuple[bool, bool]:
        """Returns (fatal_stop, had_established_session)."""
        cookie_header = self.cookie_store.get(origin)
        try:
            import websockets  # type: ignore  # noqa: F401
            has_ws = True
        except Exception:
            has_ws = False

        ws_timeout = max(3.5, min(7.0, float(remaining_sec) * 0.65))
        if has_ws:
            if stop_ev.is_set():
                return True, True
            ws_outcome = asyncio.run(self._ws_cycle(gen, origin, pin, cookie_header, stop_ev, open_timeout=ws_timeout))
            if ws_outcome == "fatal_pin":
                self._reg_event.set()
                return True, False
            if ws_outcome == "needs_auth":
                self._reg_event.set()
                return True, False
            if ws_outcome == "stopped":
                return True, True
            if ws_outcome == "was_connected":
                return False, True

        # HTTP Polling fallback (periodically yields back to upgrade to WebSocket)
        http_timeout = max(3.0, min(5.0, float(remaining_sec)))
        return self._http_poll_cycle(gen, origin, pin, cookie_header, stop_ev, request_timeout=http_timeout)

    async def _ws_cycle(
        self,
        gen: int,
        origin: str,
        pin: str,
        cookie_header: str,
        stop_ev: threading.Event,
        open_timeout: float = 7.0,
    ) -> str:
        import websockets  # type: ignore

        ws_url = ws_url_for(origin)
        extra_headers: dict[str, str] = {"Origin": origin}
        if cookie_header:
            extra_headers["Cookie"] = cookie_header

        was_connected = False
        send_lock = asyncio.Lock()
        ws_to = max(3.0, float(open_timeout))

        configure_system_ssl()
        ws_supports_binary = False
        probe_pending = False
        try:
            async with websockets.connect(
                ws_url,
                additional_headers=extra_headers,
                origin=origin,
                max_size=64 * 1024 * 1024,
                open_timeout=ws_to,
                ping_interval=15,
                ping_timeout=15,
                compression=None,
            ) as ws:
                if stop_ev.is_set():
                    return "stopped"
                try:
                    _ws_sock = ws.transport.get_extra_info("socket") if getattr(ws, "transport", None) else None
                    if _ws_sock is not None:
                        _ws_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except Exception:
                    pass

                pc_info = self._build_pc_info("websocket")
                await ws.send(json.dumps({
                    "type": "register_pc",
                    "pin": pin,
                    "pcInfo": pc_info,
                }))

                reg_raw = await asyncio.wait_for(ws.recv(), timeout=min(6.5, ws_to))
                reg_msg = json.loads(reg_raw)

                if reg_msg.get("type") == "error":
                    err_txt = str(reg_msg.get("message") or reg_msg.get("code") or "Registration rejected")
                    with self._lock:
                        if gen == self._gen:
                            self.status = "error"
                            self.transport = "none"
                            self.last_error = err_txt
                    self._log(f"התחברות לענן נדחתה: {err_txt}")
                    return "needs_auth"

                if reg_msg.get("type") == "pc_registered":
                    was_connected = True
                    now = time.time()
                    with self._lock:
                        if gen == self._gen:
                            self.status = "connected"
                            self.transport = "websocket"
                            self.session_id = reg_msg.get("sessionId")
                            self.last_error = ""
                            self.last_connected_at = now
                            self.last_ping_at = now
                    self._reg_event.set()
                    self._log(f"חובר ישירות לשרת הענן (WebSocket): {origin}")
                    if callable(self._on_connected_fn):
                        try:
                            self._on_connected_fn(origin)
                        except Exception:
                            pass
                    if reg_msg.get("binaryFrames"):
                        ws_supports_binary = True
                        if callable(self._on_binary_capability_fn):
                            try:
                                self._on_binary_capability_fn(origin, True)
                            except Exception:
                                pass
                    else:
                        probe_pending = True
                        try:
                            await ws.send(encode_cuab_frame({
                                "type": "PC_PING",
                                "binaryProbe": True,
                                "pcInfo": pc_info,
                            }))
                        except Exception:
                            probe_pending = False

                last_rx_at = time.time()

                async def _heartbeat() -> None:
                    nonlocal probe_pending
                    while not stop_ev.is_set():
                        await asyncio.sleep(10.0)
                        if stop_ev.is_set():
                            return
                        if probe_pending:
                            probe_pending = False
                            if callable(self._on_binary_capability_fn):
                                try:
                                    self._on_binary_capability_fn(origin, False)
                                except Exception:
                                    pass
                        if (time.time() - last_rx_at) > 32.0:
                            self._log("חיבור WebSocket לענן אינו מגיב — מאתחל חיבור מחדש...")
                            try:
                                await ws.close()
                            except Exception:
                                pass
                            return
                        async with send_lock:
                            await asyncio.wait_for(
                                ws.send(json.dumps({
                                    "type": "PC_PING",
                                    "pcInfo": self._build_pc_info("websocket"),
                                })),
                                timeout=8.0,
                            )

                async def _stop_watcher() -> None:
                    while not stop_ev.is_set():
                        await asyncio.sleep(0.25)
                    try:
                        await ws.close()
                    except Exception:
                        pass

                hb_task = asyncio.create_task(_heartbeat())
                stop_task = asyncio.create_task(_stop_watcher())
                in_flight: set[asyncio.Task[Any]] = set()
                loop = asyncio.get_running_loop()

                async def _run_command(msg_obj: dict[str, Any]) -> None:
                    action = str(msg_obj.get("action") or "exec")
                    params = msg_obj.get("params") if isinstance(msg_obj.get("params"), dict) else {}
                    action_id = msg_obj.get("actionId")
                    try:
                        res = await loop.run_in_executor(self._executor, self._execute_fn, action, params)
                    except Exception as exc:
                        res = {"success": False, "error": str(exc)}
                    with self._lock:
                        self.commands_executed += 1
                    if ws_supports_binary:
                        clean_res, raw_bytes, bin_meta = _extract_binary_result(res, action=action)
                        if raw_bytes is not None and bin_meta is not None:
                            frame = encode_cuab_frame(
                                {
                                    "type": "PC_ACTION_RESULT",
                                    "actionId": action_id,
                                    "result": clean_res,
                                    "_binaryMeta": bin_meta,
                                },
                                raw_bytes,
                            )
                            async with send_lock:
                                await ws.send(frame)
                            return
                    payload = {
                        "type": "PC_ACTION_RESULT",
                        "actionId": action_id,
                        "result": res,
                    }
                    async with send_lock:
                        await ws.send(json.dumps(payload, ensure_ascii=False))

                async def _run_batch(msg_obj: dict[str, Any]) -> None:
                    raw_steps = msg_obj.get("steps")
                    steps = raw_steps if isinstance(raw_steps, list) else []
                    parallel = bool(msg_obj.get("parallel", False))
                    stop_on_error = bool(msg_obj.get("stopOnError", False))
                    action_id = msg_obj.get("actionId")

                    def _exec_one(st_obj: Any) -> dict[str, Any]:
                        if not isinstance(st_obj, dict):
                            return {"success": False, "error": "Invalid step object"}
                        st_act = str(st_obj.get("action") or "exec")
                        st_params = st_obj.get("params") if isinstance(st_obj.get("params"), dict) else {}
                        try:
                            out = self._execute_fn(st_act, st_params)
                            return out if isinstance(out, dict) else {"success": True, "result": out}
                        except Exception as exc:
                            return {"success": False, "error": str(exc)}

                    def _run_seq() -> list[dict[str, Any]]:
                        out_list: list[dict[str, Any]] = []
                        for st in steps:
                            r = _exec_one(st)
                            out_list.append(r)
                            if stop_on_error and r.get("success") is False:
                                break
                        return out_list

                    try:
                        if parallel and len(steps) > 1:
                            results = list(await asyncio.gather(*(loop.run_in_executor(self._executor, _exec_one, st) for st in steps)))
                        else:
                            results = await loop.run_in_executor(self._executor, _run_seq)
                    except Exception as exc:
                        results = [{"success": False, "error": str(exc)}]

                    with self._lock:
                        self.commands_executed += len(results)

                    last_bin_bytes: bytes | None = None
                    last_bin_meta: dict[str, Any] | None = None
                    cleaned_results: list[dict[str, Any]] = []
                    for idx, r in enumerate(results):
                        st_act = str(steps[idx].get("action") or "") if idx < len(steps) and isinstance(steps[idx], dict) else ""
                        if ws_supports_binary:
                            c_res, b_bytes, b_meta = _extract_binary_result(r, action=st_act)
                            if b_bytes is not None and b_meta is not None:
                                last_bin_bytes = b_bytes
                                last_bin_meta = b_meta
                            cleaned_results.append(c_res if isinstance(c_res, dict) else {"result": c_res})
                        else:
                            cleaned_results.append(r)

                    batch_res: dict[str, Any] = {
                        "success": all((r.get("success") is not False) for r in cleaned_results) if cleaned_results else True,
                        "batch": True,
                        "parallel": parallel,
                        "count": len(cleaned_results),
                        "results": cleaned_results,
                    }
                    if ws_supports_binary and last_bin_bytes is not None and last_bin_meta is not None:
                        frame = encode_cuab_frame(
                            {
                                "type": "PC_ACTION_RESULT",
                                "actionId": action_id,
                                "result": batch_res,
                                "_binaryMeta": last_bin_meta,
                            },
                            last_bin_bytes,
                        )
                        async with send_lock:
                            await ws.send(frame)
                        return

                    payload = {
                        "type": "PC_ACTION_RESULT",
                        "actionId": action_id,
                        "result": batch_res,
                    }
                    async with send_lock:
                        await ws.send(json.dumps(payload, ensure_ascii=False))

                try:
                    async for raw in ws:
                        last_rx_at = time.time()
                        if stop_ev.is_set():
                            break
                        with self._lock:
                            if gen == self._gen:
                                self.last_ping_at = last_rx_at
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        mtype = msg.get("type")
                        if mtype == "EXECUTE_PC_ACTION":
                            t = asyncio.create_task(_run_command(msg))
                            in_flight.add(t)
                            t.add_done_callback(in_flight.discard)
                        elif mtype == "EXECUTE_PC_BATCH":
                            t = asyncio.create_task(_run_batch(msg))
                            in_flight.add(t)
                            t.add_done_callback(in_flight.discard)
                        elif mtype == "PC_PONG":
                            if probe_pending:
                                probe_pending = False
                                ws_supports_binary = True
                                if callable(self._on_binary_capability_fn):
                                    try:
                                        self._on_binary_capability_fn(origin, True)
                                    except Exception:
                                        pass
                            with self._lock:
                                if gen == self._gen:
                                    self.last_ping_at = time.time()
                finally:
                    hb_task.cancel()
                    stop_task.cancel()
                    for t in list(in_flight):
                        t.cancel()

                return "stopped" if stop_ev.is_set() else ("was_connected" if was_connected else "ws_failed")

        except Exception as exc:
            if stop_ev.is_set():
                return "stopped"
            probe = probe_server_health(origin, cookie_header)
            if probe.get("needs_auth"):
                with self._lock:
                    if gen == self._gen:
                        self.status = "needs_auth"
                        self.transport = "none"
                        self.last_error = "פג תוקף אישור גוגל — יש להתחבר מחדש"
                self._log("פג תוקף אישור ההתחברות לשרת הענן")
                return "needs_auth"
            if was_connected:
                self._log(f"חיבור WebSocket לענן התנתק ({exc}), מתחבר מחדש...")
                return "was_connected"
            with self._lock:
                if gen == self._gen:
                    self.last_error = str(exc)
            return "ws_failed"

    def _http_poll_cycle(
        self,
        gen: int,
        origin: str,
        pin: str,
        cookie_header: str,
        stop_ev: threading.Event,
        request_timeout: float = 6.0,
    ) -> tuple[bool, bool]:
        sess = requests.Session()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if cookie_header:
            headers["Cookie"] = cookie_header

        pending_results: list[dict[str, Any]] = []
        had_session = False
        poll_started = time.time()

        while not stop_ev.is_set():
            with self._lock:
                if gen != self._gen:
                    return True, had_session

            payload: dict[str, Any] = {
                "pin": pin,
                "pcInfo": self._build_pc_info("http_poll"),
            }
            if pending_results:
                payload["results"] = list(pending_results)
                pending_results.clear()

            try:
                resp = sess.post(
                    f"{origin}/api/pc/poll",
                    json=payload,
                    headers=headers,
                    allow_redirects=False,
                    timeout=max(3.0, float(request_timeout)),
                )
            except Exception as exc:
                with self._lock:
                    if gen == self._gen:
                        self.status = "connecting"
                        self.transport = "none"
                        self.last_error = f"זוהה נתק בתקשורת ({exc}) — מנסה להתחבר מחדש..."
                return False, had_session

            if resp.status_code in (301, 302, 303, 307, 308) or (
                resp.status_code == 200 and "__cookie_check" in resp.text[:400]
            ):
                with self._lock:
                    if gen == self._gen:
                        self.status = "needs_auth"
                        self.transport = "none"
                        self.last_error = "נדרש אישור התחברות גוגל"
                self._reg_event.set()
                return True, had_session

            if resp.status_code == 401:
                with self._lock:
                    if gen == self._gen:
                        self.status = "needs_auth"
                        self.transport = "none"
                        self.last_error = "נדרש אימות חשבון גוגל מול שרת הענן"
                self._reg_event.set()
                return True, had_session

            if resp.status_code != 200:
                with self._lock:
                    if gen == self._gen:
                        self.status = "error"
                        self.last_error = f"שגיאת שרת HTTP {resp.status_code}"
                return False, had_session

            data = resp.json()
            now = time.time()
            if not had_session:
                had_session = True
                self._log(f"חובר ישירות לשרת הענן (HTTP Sync): {origin}")
            with self._lock:
                if gen == self._gen:
                    self.status = "connected"
                    self.transport = "http_poll"
                    self.session_id = data.get("sessionId")
                    self.last_error = ""
                    if self.last_connected_at is None:
                        self.last_connected_at = now
                    self.last_ping_at = now
            self._reg_event.set()

            commands = data.get("commands") or []
            if commands:
                for cmd in commands:
                    act = str(cmd.get("action") or "exec")
                    params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
                    aid = cmd.get("actionId")
                    try:
                        res = self._execute_fn(act, params)
                    except Exception as exc:
                        res = {"success": False, "error": str(exc)}
                    with self._lock:
                        self.commands_executed += 1
                    pending_results.append({
                        "actionId": aid,
                        "type": "PC_ACTION_RESULT",
                        "result": res,
                    })
                continue  # flush results immediately without sleep

            if (time.time() - poll_started) >= 12.0 and not pending_results:
                # Yield cleanly so _worker_entry upgrades back to zero-latency WebSocket
                return False, had_session

            stop_ev.wait(timeout=0.25)

        return True, had_session

    def _build_pc_info(self, mode: str) -> dict[str, Any]:
        base = self._pc_info_fn() if self._pc_info_fn else {}
        return {
            **base,
            "status": "online",
            "isOnline": True,
            "authenticated": True,
            "connectionMode": f"direct_{mode}",
        }
