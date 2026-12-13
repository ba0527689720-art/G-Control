# -*- coding: utf-8 -*-
"""Isolated Multi-Account WebView2 Profile & Parallel Browser Pool Manager."""

from __future__ import annotations

import json
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .chat_bridge import StudioChatBridge
from .cloud_relay import normalize_server_url
from .config import ServerConfig, get_app_base_dir, save_config


class AccountPoolManager:
    """Manages multiple isolated Google account profiles and parallel StudioChatBridge instances."""

    def __init__(
        self,
        cfg: ServerConfig,
        log_fn: Callable[[str], None],
        *,
        on_cloud_switch: Callable[[str, str], None] | None = None,
    ):
        self.cfg = cfg
        self._log = log_fn
        self._on_cloud_switch = on_cloud_switch
        self.store_path: Path = cfg.base_dir / "accounts.json"
        self.history_store_path: Path = cfg.base_dir / "chat_histories.json"
        self.profiles_root: Path = cfg.base_dir / "webview_profiles"
        self._history_cache: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._win_init_lock = threading.Lock()
        self._window_factory: Callable[[dict[str, Any], StudioChatBridge], Any] | None = None
        self._accounts: list[dict[str, Any]] = []
        self._bridges: dict[str, StudioChatBridge] = {}
        self.active_account_id: str = "default"
        self._load_history_cache_locked()
        self._load_or_init()

    def _default_account_template(self) -> dict[str, Any]:
        now = time.time()
        return {
            "id": "default",
            "name": "חשבון ראשי",
            "email": "",
            "studio_url": str(self.cfg.studio_url or "").strip(),
            "cloud_server_url": normalize_server_url(self.cfg.cloud_server_url),
            "cloud_pin": str(self.cfg.cloud_pin or "").strip(),
            "profile_dir": str(Path(self.cfg.webview_profile_dir).resolve()),
            "is_default": True,
            "created_at": now,
            "updated_at": now,
        }

    def _sanitize_account(self, raw: dict[str, Any], *, is_default: bool = False) -> dict[str, Any]:
        now = time.time()
        acc_id = "default" if is_default else str(raw.get("id") or f"acc_{secrets.token_hex(4)}").strip()
        default_prof = (
            Path(self.cfg.webview_profile_dir).resolve()
            if acc_id == "default"
            else (self.profiles_root / acc_id).resolve()
        )
        raw_prof = str(raw.get("profile_dir") or "").strip()
        prof_path = Path(raw_prof).resolve() if raw_prof else default_prof
        prof_path.mkdir(parents=True, exist_ok=True)
        return {
            "id": acc_id,
            "name": str(raw.get("name") or ("חשבון ראשי" if acc_id == "default" else "חשבון חדש")).strip(),
            "email": str(raw.get("email") or "").strip(),
            "studio_url": str(raw.get("studio_url") or self.cfg.studio_url or "").strip(),
            "cloud_server_url": normalize_server_url(raw.get("cloud_server_url") or ""),
            "cloud_pin": str(raw.get("cloud_pin") or "").strip(),
            "profile_dir": str(prof_path),
            "is_default": acc_id == "default",
            "created_at": float(raw.get("created_at") or now),
            "updated_at": float(raw.get("updated_at") or now),
        }

    def _load_history_cache_locked(self) -> None:
        with self._lock:
            if not self.history_store_path.exists():
                self._history_cache = {}
                return
            try:
                raw = json.loads(self.history_store_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    cleaned: dict[str, dict[str, Any]] = {}
                    for aid, val in raw.items():
                        if isinstance(val, dict) and isinstance(val.get("history"), list):
                            cleaned[str(aid)] = {
                                "history": [dict(x) for x in val["history"] if isinstance(x, dict) and x.get("title")],
                                "active_title": str(val.get("active_title") or "").strip(),
                                "updated_at": float(val.get("updated_at") or 0.0),
                            }
                    self._history_cache = cleaned
            except Exception:
                self._history_cache = {}

    def _save_history_cache_locked(self) -> None:
        try:
            self.cfg.base_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.history_store_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._history_cache, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.history_store_path)
        except Exception:
            pass

    def save_cached_history(self, account_id: str, history: list[dict[str, Any]], active_title: str = "") -> None:
        aid = str(account_id or "default").strip() or "default"
        clean_hist = [dict(x) for x in (history or []) if isinstance(x, dict) and x.get("title")]
        if not clean_hist:
            return
        with self._lock:
            prev = self._history_cache.get(aid) or {}
            eff_title = str(active_title or prev.get("active_title") or "").strip()
            self._history_cache[aid] = {
                "history": clean_hist,
                "active_title": eff_title,
                "updated_at": time.time(),
            }
            self._save_history_cache_locked()

    def get_cached_history(self, account_id: str | None = None) -> tuple[list[dict[str, Any]], str]:
        with self._lock:
            acc = self.resolve_account(account_id)
            aid = str((acc or {}).get("id") or account_id or self.active_account_id or "default").strip()
            entry = self._history_cache.get(aid) or {}
            return [dict(x) for x in (entry.get("history") or [])], str(entry.get("active_title") or "").strip()

    def _save_locked(self) -> None:
        self.cfg.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_suffix(".tmp")
        payload = {
            "active_account_id": self.active_account_id,
            "accounts": self._accounts,
        }
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.store_path)

    def _load_or_init(self) -> None:
        with self._lock:
            self.profiles_root.mkdir(parents=True, exist_ok=True)
            loaded: list[dict[str, Any]] = []
            active_id = "default"
            if self.store_path.exists():
                try:
                    raw = json.loads(self.store_path.read_text(encoding="utf-8-sig"))
                    if isinstance(raw, dict):
                        active_id = str(raw.get("active_account_id") or "default").strip() or "default"
                        for item in (raw.get("accounts") or []):
                            if isinstance(item, dict):
                                aid = str(item.get("id") or "").strip()
                                loaded.append(self._sanitize_account(item, is_default=(aid == "default")))
                except Exception:
                    loaded = []
            if not any(a["id"] == "default" for a in loaded):
                loaded.insert(0, self._default_account_template())
            # Keep default account's profile_dir synced cleanly
            seen: set[str] = set()
            deduped: list[dict[str, Any]] = []
            for a in loaded:
                if a["id"] in seen:
                    continue
                seen.add(a["id"])
                deduped.append(a)
            self._accounts = deduped
            if not any(a["id"] == active_id for a in self._accounts):
                active_id = "default"
            self.active_account_id = active_id
            # Sync cfg to active account on boot if active account has explicit URLs
            active_acc = self.resolve_account(active_id)
            if active_acc:
                if not active_acc.get("studio_url") and self.cfg.studio_url:
                    active_acc["studio_url"] = self.cfg.studio_url
                if not active_acc.get("cloud_server_url") and self.cfg.cloud_server_url:
                    active_acc["cloud_server_url"] = normalize_server_url(self.cfg.cloud_server_url)
                if not active_acc.get("cloud_pin") and self.cfg.cloud_pin:
                    active_acc["cloud_pin"] = self.cfg.cloud_pin
                if active_acc.get("studio_url"):
                    self.cfg.studio_url = active_acc["studio_url"]
                if active_acc.get("cloud_server_url"):
                    self.cfg.cloud_server_url = active_acc["cloud_server_url"]
                if active_acc.get("cloud_pin"):
                    self.cfg.cloud_pin = active_acc["cloud_pin"]
            self._save_locked()
            # Pre-create bridge object for active account (window attached later)
            if active_acc:
                self._get_or_create_bridge_locked(active_acc)

    def set_window_factory(self, factory: Callable[[dict[str, Any], StudioChatBridge], Any]) -> None:
        with self._lock:
            self._window_factory = factory

    def _get_or_create_bridge_locked(self, acc: dict[str, Any]) -> StudioChatBridge:
        aid = acc["id"]
        br = self._bridges.get(aid)
        if br is None:
            br = StudioChatBridge(
                self.cfg,
                self._log,
                account_id=aid,
                account_name=acc.get("name") or aid,
                profile_dir=acc.get("profile_dir") or "",
                studio_url=acc.get("studio_url") or self.cfg.studio_url,
                on_history_synced=self.save_cached_history,
            )
            cached_h, cached_t = self.get_cached_history(aid)
            if cached_h:
                br.history = cached_h
            if cached_t:
                br.active_title = cached_t
            self._bridges[aid] = br
        else:
            br.account_name = acc.get("name") or br.account_name
            br.profile_dir = acc.get("profile_dir") or br.profile_dir
        return br

    def resolve_account(self, identifier: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            key = str(identifier or "").strip()
            if not key or key == "__active__":
                key = self.active_account_id
            for a in self._accounts:
                if a["id"] == key:
                    return dict(a)
            kl = key.lower()
            for a in self._accounts:
                if a.get("email") and a["email"].strip().lower() == kl:
                    return dict(a)
            for a in self._accounts:
                if a.get("name") and a["name"].strip().lower() == kl:
                    return dict(a)
            return None

    def get_profile_dir(self, identifier: str | None = None) -> Path:
        acc = self.resolve_account(identifier)
        if acc and acc.get("profile_dir"):
            p = Path(str(acc["profile_dir"])).resolve()
            p.mkdir(parents=True, exist_ok=True)
            return p
        p = Path(self.cfg.webview_profile_dir).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    def get_bridge(self, identifier: str | None = None, *, ensure_window: bool = False) -> StudioChatBridge:
        with self._lock:
            acc = self.resolve_account(identifier)
            if acc is None:
                if identifier and str(identifier).strip() not in ("", "__active__"):
                    raise ValueError(f"החשבון לא נמצא: {identifier}")
                acc = self._accounts[0]
            br = self._get_or_create_bridge_locked(acc)
            factory = self._window_factory
            has_win = br._window is not None

        if ensure_window and not has_win and factory is not None:
            with self._win_init_lock:
                if br._window is None:
                    win = factory(dict(acc), br)
                    if win is not None and br._window is None:
                        br.attach_window(win)
        return br

    def get_active_bridge(self, *, ensure_window: bool = False) -> StudioChatBridge:
        return self.get_bridge(self.active_account_id, ensure_window=ensure_window)

    def ensure_active_window(self) -> dict[str, Any]:
        br = self.get_active_bridge(ensure_window=True)
        return {
            "success": True,
            "account_id": br.account_id,
            "account_name": br.account_name,
            "initialized": br._window is not None,
            "studio_url": br.studio_url,
        }

    def list_accounts(self) -> dict[str, Any]:
        with self._lock:
            active_id = self.active_account_id
            items: list[dict[str, Any]] = []
            for a in self._accounts:
                entry = dict(a)
                entry["is_active"] = a["id"] == active_id
                br = self._bridges.get(a["id"])
                if br is not None:
                    summary = br.get_summary()
                    entry["bridge_status"] = summary.get("status", "idle")
                    entry["window_initialized"] = br._window is not None
                    entry["bg_visible"] = bool(summary.get("bg_visible"))
                    entry["active_title"] = summary.get("active_title", "")
                    entry["running"] = bool(summary.get("running"))
                    entry["current_page_url"] = br.current_page_url
                else:
                    entry["bridge_status"] = "idle"
                    entry["window_initialized"] = False
                    entry["bg_visible"] = False
                    entry["active_title"] = ""
                    entry["running"] = False
                    entry["current_page_url"] = a.get("studio_url", "")
                items.append(entry)
        return {
            "success": True,
            "active_account_id": active_id,
            "accounts": items,
            "count": len(items),
        }

    def create_account(self, data: dict[str, Any]) -> dict[str, Any]:
        name = str(data.get("name") or "").strip() or "חשבון חדש"
        email = str(data.get("email") or "").strip()
        studio_url = str(data.get("studio_url") or self.cfg.studio_url or "").strip()
        cloud_server_url = normalize_server_url(data.get("cloud_server_url") or "")
        cloud_pin = str(data.get("cloud_pin") or "").strip()
        now = time.time()

        with self._lock:
            acc_id = f"acc_{secrets.token_hex(4)}"
            prof_dir = (self.profiles_root / acc_id).resolve()
            prof_dir.mkdir(parents=True, exist_ok=True)
            acc = {
                "id": acc_id,
                "name": name,
                "email": email,
                "studio_url": studio_url,
                "cloud_server_url": cloud_server_url,
                "cloud_pin": cloud_pin,
                "profile_dir": str(prof_dir),
                "is_default": False,
                "created_at": now,
                "updated_at": now,
            }
            self._accounts.append(acc)
            self._save_locked()
            self._get_or_create_bridge_locked(acc)

        self._log(f"נוצר פרופיל חשבון מבודד חדש: {name} ({acc_id})")

        if data.get("open_login"):
            self.open_account_login(acc_id, url=str(data.get("login_url") or ""), visible=True)
        elif data.get("init_window"):
            self.get_bridge(acc_id, ensure_window=True)

        if data.get("switch"):
            return self.switch_account(acc_id)

        return {"success": True, "account": acc, **self.list_accounts()}

    def update_account(self, identifier: str, patch: dict[str, Any]) -> dict[str, Any]:
        target_id = ""
        new_studio = ""
        is_active = False
        cloud_changed = False
        new_cloud_url = ""
        new_cloud_pin = ""

        with self._lock:
            acc_ref: dict[str, Any] | None = None
            key = str(identifier or "").strip() or self.active_account_id
            for a in self._accounts:
                if a["id"] == key or (a.get("name") and a["name"].strip().lower() == key.lower()):
                    acc_ref = a
                    break
            if acc_ref is None:
                return {"success": False, "error": f"החשבון לא נמצא: {identifier}"}

            target_id = acc_ref["id"]
            if "name" in patch and str(patch["name"] or "").strip():
                acc_ref["name"] = str(patch["name"]).strip()
            if "email" in patch:
                acc_ref["email"] = str(patch["email"] or "").strip()
            if "studio_url" in patch:
                new_studio = str(patch["studio_url"] or "").strip()
                if new_studio != acc_ref.get("studio_url"):
                    acc_ref["studio_url"] = new_studio
            if "cloud_server_url" in patch:
                acc_ref["cloud_server_url"] = normalize_server_url(patch["cloud_server_url"] or "")
            if "cloud_pin" in patch:
                acc_ref["cloud_pin"] = str(patch["cloud_pin"] or "").strip()
            acc_ref["updated_at"] = time.time()
            self._save_locked()
            updated_copy = dict(acc_ref)

            br = self._bridges.get(target_id)
            if br is not None:
                br.account_name = updated_copy["name"]

            is_active = target_id == self.active_account_id
            if is_active:
                if updated_copy.get("studio_url"):
                    self.cfg.studio_url = updated_copy["studio_url"]
                if updated_copy.get("cloud_server_url"):
                    c_u = updated_copy["cloud_server_url"]
                    c_p = updated_copy.get("cloud_pin") or self.cfg.cloud_pin
                    if c_u != normalize_server_url(self.cfg.cloud_server_url) or (c_p and c_p != self.cfg.cloud_pin):
                        cloud_changed = True
                    self.cfg.cloud_server_url = c_u
                    if updated_copy.get("cloud_pin"):
                        self.cfg.cloud_pin = updated_copy["cloud_pin"]
                    new_cloud_url = self.cfg.cloud_server_url
                    new_cloud_pin = self.cfg.cloud_pin
                save_config(self.cfg)

        if br is not None and new_studio:
            try:
                br.set_studio_url(new_studio)
            except Exception:
                pass

        if cloud_changed and new_cloud_url and self._on_cloud_switch is not None:
            threading.Thread(
                target=self._on_cloud_switch,
                args=(new_cloud_url, new_cloud_pin),
                daemon=True,
                name=f"cloud-switch-{target_id}",
            ).start()

        self._log(f"עודכנו הגדרות החשבון: {updated_copy['name']}")
        return {"success": True, "account": updated_copy, **self.list_accounts()}

    def delete_account(self, identifier: str) -> dict[str, Any]:
        removed: dict[str, Any] | None = None
        br: StudioChatBridge | None = None
        switched_to_default = False

        with self._lock:
            key = str(identifier or "").strip()
            idx = -1
            for i, a in enumerate(self._accounts):
                if a["id"] == key or (a.get("name") and a["name"].strip().lower() == key.lower()):
                    idx = i
                    break
            if idx < 0:
                return {"success": False, "error": f"החשבון לא נמצא: {identifier}"}
            if self._accounts[idx]["id"] == "default":
                return {"success": False, "error": "לא ניתן למחוק את חשבון ברירת המחדל הראשי"}
            removed = self._accounts.pop(idx)
            br = self._bridges.pop(removed["id"], None)
            if self.active_account_id == removed["id"]:
                self.active_account_id = "default"
                switched_to_default = True
            self._save_locked()

        if br is not None:
            try:
                setattr(br, "_allow_destroy", True)
                br.stop()
            except Exception:
                pass

        prof = Path(str(removed.get("profile_dir") or ""))
        if prof and self.profiles_root in prof.parents and prof.exists():
            try:
                shutil.rmtree(prof, ignore_errors=True)
            except Exception:
                pass

        if switched_to_default:
            self.switch_account("default", ensure_window=False)

        self._log(f"נמחק פרופיל החשבון: {removed.get('name', removed['id'])}")
        return {"success": True, "deleted_id": removed["id"], **self.list_accounts()}

    def switch_account(self, identifier: str, *, ensure_window: bool = True) -> dict[str, Any]:
        target_acc = self.resolve_account(identifier)
        if target_acc is None:
            return {"success": False, "error": f"החשבון לא נמצא: {identifier}"}

        old_br: StudioChatBridge | None = None
        cloud_changed = False
        target_cloud = ""
        target_pin = ""

        with self._lock:
            prev_id = self.active_account_id
            if prev_id != target_acc["id"]:
                old_br = self._bridges.get(prev_id)
            self.active_account_id = target_acc["id"]
            self._save_locked()

            target_studio = str(target_acc.get("studio_url") or "").strip()
            if target_studio:
                self.cfg.studio_url = target_studio

            acc_cloud = normalize_server_url(target_acc.get("cloud_server_url") or "")
            acc_pin = str(target_acc.get("cloud_pin") or "").strip()
            if acc_cloud:
                cur_cloud = normalize_server_url(self.cfg.cloud_server_url)
                cur_pin = str(self.cfg.cloud_pin or "").strip()
                use_pin = acc_pin or cur_pin
                if acc_cloud != cur_cloud or (acc_pin and acc_pin != cur_pin):
                    cloud_changed = True
                self.cfg.cloud_server_url = acc_cloud
                if acc_pin:
                    self.cfg.cloud_pin = acc_pin
                target_cloud = acc_cloud
                target_pin = use_pin
            save_config(self.cfg)

        if old_br is not None and old_br.bg_visible:
            try:
                old_br.toggle_window(False)
            except Exception:
                pass

        br = self.get_bridge(target_acc["id"], ensure_window=ensure_window)
        if target_acc.get("studio_url") and br.studio_url != target_acc["studio_url"]:
            try:
                br.set_studio_url(target_acc["studio_url"])
            except Exception:
                pass

        if cloud_changed and target_cloud and self._on_cloud_switch is not None:
            threading.Thread(
                target=self._on_cloud_switch,
                args=(target_cloud, target_pin),
                daemon=True,
                name=f"cloud-switch-{target_acc['id']}",
            ).start()

        self._log(f"הוחלף חשבון פעיל ל: {target_acc['name']} ({target_acc['id']})")
        return {
            "success": True,
            "switched_to": target_acc["id"],
            "account": target_acc,
            "cloud_reconnecting": cloud_changed,
            "chat": br.get_state(),
            **self.list_accounts(),
        }

    def open_account_login(
        self,
        identifier: str | None = None,
        *,
        url: str = "",
        visible: bool = True,
    ) -> dict[str, Any]:
        br = self.get_bridge(identifier, ensure_window=False)
        if visible and br._window is None:
            setattr(br, "_want_visible", True)
        br = self.get_bridge(identifier, ensure_window=True)
        nav_url = str(url or "").strip()
        if br._window is None:
            # Headless server mode: launch visible standalone isolated browser window for this profile
            import subprocess
            import sys
            target_u = nav_url or br.studio_url or "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Faistudio.google.com%2F"
            popen_kw: dict[str, Any] = {"cwd": str(get_app_base_dir())}
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 1
                popen_kw["startupinfo"] = si
            auth_cmd = (
                [sys.executable, "--cloud-auth-window"]
                if getattr(sys, "frozen", False)
                else [sys.executable, "-m", "app.cloud_auth_window"]
            )
            subprocess.Popen(
                [
                    *auth_cmd,
                    "--mode",
                    "login",
                    "--target-url",
                    target_u,
                    "--port",
                    str(self.cfg.port),
                    "--profile-dir",
                    str(br.profile_dir),
                ],
                **popen_kw,
            )
            return {
                "success": True,
                "opened_external": True,
                "account_id": br.account_id,
                "account_name": br.account_name,
                "profile_dir": br.profile_dir,
                "bg_visible": True,
                "status": br.status,
                "current_page_url": target_u,
            }
        if nav_url:
            br.navigate(nav_url)
        elif br.status == "needs_login" and not br.current_page_url:
            br.navigate("https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Faistudio.google.com%2F")
        if visible:
            br.toggle_window(True)
        return {
            "success": True,
            "account_id": br.account_id,
            "account_name": br.account_name,
            "profile_dir": br.profile_dir,
            "bg_visible": br.bg_visible,
            "status": br.status,
            "current_page_url": br.current_page_url,
        }

    def sync_active_urls(
        self,
        *,
        studio_url: str | None = None,
        cloud_server_url: str | None = None,
        cloud_pin: str | None = None,
    ) -> None:
        with self._lock:
            for a in self._accounts:
                if a["id"] == self.active_account_id:
                    changed = False
                    if studio_url is not None and str(studio_url).strip():
                        a["studio_url"] = str(studio_url).strip()
                        changed = True
                    if cloud_server_url is not None:
                        a["cloud_server_url"] = normalize_server_url(cloud_server_url)
                        changed = True
                    if cloud_pin is not None:
                        a["cloud_pin"] = str(cloud_pin).strip()
                        changed = True
                    if changed:
                        a["updated_at"] = time.time()
                        self._save_locked()
                    break

    def inspect_all_accounts(self, cookie_store: Any = None) -> dict[str, Any]:
        info = self.list_accounts()
        accounts_out: list[dict[str, Any]] = []
        for entry in info.get("accounts", []):
            prof = Path(str(entry.get("profile_dir") or ""))
            cookie_paths = [
                prof / "EBWebView" / "Default" / "Network" / "Cookies",
                prof / "EBWebView" / "Default" / "Cookies",
            ]
            cookie_size = 0
            for cp in cookie_paths:
                try:
                    if cp.exists() and cp.is_file():
                        cookie_size = max(cookie_size, int(cp.stat().st_size))
                except Exception:
                    pass
            c_url = normalize_server_url(entry.get("cloud_server_url") or "")
            has_cloud_auth = False
            if cookie_store is not None and c_url:
                try:
                    has_cloud_auth = bool(cookie_store.get(c_url))
                except Exception:
                    has_cloud_auth = False
            enriched = dict(entry)
            enriched["has_browser_cookies"] = cookie_size > 4096
            enriched["cookies_size_bytes"] = cookie_size
            enriched["has_cloud_auth"] = has_cloud_auth
            accounts_out.append(enriched)
        info["accounts"] = accounts_out
        return info

    def logout_account(
        self,
        identifier: str | None = None,
        *,
        cloud_relay: Any = None,
        reload_window: bool = True,
        clear_cloud_auth: bool = True,
    ) -> dict[str, Any]:
        acc = self.resolve_account(identifier)
        if acc is None:
            return {"success": False, "error": f"החשבון לא נמצא: {identifier}"}
        acc_id = acc["id"]
        prof_dir = self.get_profile_dir(acc_id)
        acc_cloud = normalize_server_url(acc.get("cloud_server_url") or "")

        if clear_cloud_auth and cloud_relay is not None:
            try:
                if acc_cloud:
                    cloud_relay.clear_auth(acc_cloud)
                if acc_id == self.active_account_id:
                    cloud_relay.clear_auth(None)
            except Exception:
                pass

        cleared_live = False
        br: StudioChatBridge | None = None
        with self._lock:
            br = self._bridges.get(acc_id)
        if br is not None and br._window is not None:
            try:
                br._window.clear_cookies()
                cleared_live = True
            except Exception:
                pass
            if reload_window:
                try:
                    br.navigate("https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Faistudio.google.com%2F")
                except Exception:
                    pass
            try:
                with br._lock:
                    br._last_error = "נדרשת התחברות לגוגל"
            except Exception:
                pass

        if not cleared_live and cloud_relay is not None:
            try:
                cloud_relay.clear_webview_profile_cookies_fallback(prof_dir)
            except Exception:
                pass

        self._log(f"בוצעה התנתקות וניקוי עוגיות לחשבון: {acc.get('name', acc_id)}")
        return {
            "success": True,
            "account_id": acc_id,
            "account_name": acc.get("name", acc_id),
            "cleared_live": cleared_live,
            **self.list_accounts(),
        }

    def logout_all_accounts(self, cloud_relay: Any = None) -> dict[str, Any]:
        with self._lock:
            ids = [a["id"] for a in self._accounts]
        logged_out = []
        for aid in ids:
            res = self.logout_account(aid, cloud_relay=cloud_relay, reload_window=True, clear_cloud_auth=False)
            if res.get("success"):
                logged_out.append(aid)
        if cloud_relay is not None:
            try:
                cloud_relay.clear_auth(None)
                cloud_relay.disconnect()
            except Exception:
                pass
        self._log(f"בוצעה התנתקות וניקוי עוגיות מכל החשבונות ({len(logged_out)})")
        return {
            "success": True,
            "logged_out_count": len(logged_out),
            "logged_out_ids": logged_out,
            **self.list_accounts(),
        }

    def stop_all(self) -> None:
        with self._lock:
            bridges = list(self._bridges.values())
        for br in bridges:
            try:
                setattr(br, "_allow_destroy", True)
                br.stop()
            except Exception:
                pass
