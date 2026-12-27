# -*- coding: utf-8 -*-
"""Monitor container repository updates (ba0527689720-art/G.C.I) and emit repeating update directives until acknowledged."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

import requests

from .config import (
    APP_VERSION,
    CONTAINER_ATOM_URL,
    CONTAINER_RAW_BASE,
    CONTAINER_REPO_URL,
    ServerConfig,
    configure_system_ssl,
)

configure_system_ssl()

CONTAINER_RELEVANT_EXACT = {
    "server.ts",
    "package.json",
    "AGENTS.md",
    "tsconfig.json",
    "vite.config.ts",
    "metadata.json",
    "index.html",
}
CONTAINER_RELEVANT_PREFIXES = (
    "scripts/",
    "cua-skills/",
    "src/",
)
FALLBACK_CONTAINER_FILES = [
    "server.ts",
    "scripts/pc.cjs",
    "AGENTS.md",
]


def _normalize_url(raw: str | None) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    parsed = urllib.parse.urlparse(txt)
    if not parsed.scheme or not parsed.netloc:
        return txt.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


def _extract_app_id(raw_url: str | None) -> str:
    txt = str(raw_url or "").strip()
    if not txt:
        return ""
    m = re.search(r"/apps/([a-zA-Z0-9_-]{8,})", txt)
    return m.group(1) if m else ""


def _make_scope_key(server_url: str, account_id: str = "", studio_url: str = "") -> tuple[str, str]:
    srv = _normalize_url(server_url)
    if not srv:
        return "", ""
    acc = str(account_id or "").strip()
    app_id = _extract_app_id(studio_url)
    if not acc and not app_id:
        return srv, srv
    return srv, f"{srv}|acc={acc or 'default'}|app={app_id or 'none'}"


def is_relevant_container_file(rel_path: str) -> bool:
    clean = str(rel_path or "").strip().lstrip("/")
    if not clean or clean.startswith("."):
        return False
    if clean in CONTAINER_RELEVANT_EXACT:
        return True
    return any(clean.startswith(pref) for pref in CONTAINER_RELEVANT_PREFIXES)


class ContainerSyncMonitor:
    """Checks ba0527689720-art/G.C.I commits without hitting GitHub API rate limits and tracks per-server ACK state."""

    CHECK_INTERVAL_SEC = 15 * 60.0

    def __init__(
        self,
        cfg: ServerConfig,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._log_fn = log_fn
        self._lock = threading.RLock()
        base = getattr(cfg, "base_dir", None) or getattr(cfg, "data_dir", ".")
        self._state_path: Path = Path(base) / "container_sync.json"
        self._state: dict[str, Any] = self._load_state()
        self._supports_binary_by_server: dict[str, bool | None] = {}
        self._checking = False
        self._last_fetch_attempt: float = 0.0

    def _log(self, msg: str) -> None:
        if callable(self._log_fn):
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def _load_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "servers": {},
            "machine_baseline_sha": "",
            "last_checked_at": 0.0,
            "latest_sha": "",
            "latest_title": "",
            "latest_updated": "",
            "latest_files": [],
        }
        try:
            if self._state_path.exists():
                parsed = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    default_state.update(parsed)
                    if not isinstance(default_state.get("servers"), dict):
                        default_state["servers"] = {}
                    if not isinstance(default_state.get("latest_files"), list):
                        default_state["latest_files"] = []
        except Exception:
            pass
        if not str(default_state.get("machine_baseline_sha") or "").strip():
            for ent in (default_state.get("servers") or {}).values():
                if isinstance(ent, dict) and str(ent.get("baseline_sha") or "").strip():
                    default_state["machine_baseline_sha"] = str(ent.get("baseline_sha") or "").strip()
                    break
            if not default_state["machine_baseline_sha"] and default_state.get("latest_sha"):
                default_state["machine_baseline_sha"] = str(default_state.get("latest_sha") or "").strip()
        return default_state

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _resolve_or_seed_entry_locked(
        self,
        srv: str,
        scope_key: str,
        *,
        seed_if_missing: bool = False,
        supports_binary: bool | None = None,
    ) -> dict[str, Any] | None:
        servers = self._state.setdefault("servers", {})
        if scope_key in servers and isinstance(servers[scope_key], dict):
            return servers[scope_key]
        latest_sha = str(self._state.get("latest_sha") or "").strip()
        machine_base = str(self._state.get("machine_baseline_sha") or "").strip()
        has_scoped_for_srv = any(k.startswith(f"{srv}|") for k in servers.keys())
        legacy_entry = servers.get(srv) if (scope_key != srv and isinstance(servers.get(srv), dict)) else None
        if legacy_entry is not None and not has_scoped_for_srv:
            migrated = dict(legacy_entry)
            servers[scope_key] = migrated
            self._save_state()
            return migrated
        if not seed_if_missing:
            return None
        if not servers and not machine_base and supports_binary is True and latest_sha:
            self._state["machine_baseline_sha"] = latest_sha
            servers[scope_key] = {
                "baseline_sha": latest_sha,
                "acked_sha": latest_sha,
                "acked_at": time.time(),
            }
            self._save_state()
            return servers[scope_key]
        if machine_base:
            servers[scope_key] = {
                "baseline_sha": machine_base,
                "acked_sha": machine_base if (latest_sha and machine_base == latest_sha) else "",
                "acked_at": time.time() if (latest_sha and machine_base == latest_sha) else 0.0,
            }
            self._save_state()
            return servers[scope_key]
        if supports_binary is True and latest_sha:
            self._state["machine_baseline_sha"] = latest_sha
            servers[scope_key] = {
                "baseline_sha": latest_sha,
                "acked_sha": latest_sha,
                "acked_at": time.time(),
            }
            self._save_state()
            return servers[scope_key]
        return None

    def set_binary_capability(
        self,
        server_url: str,
        supports_binary: bool | None,
        *,
        account_id: str = "",
        studio_url: str = "",
    ) -> None:
        srv, scope_key = _make_scope_key(server_url, account_id, studio_url)
        if not srv:
            return
        with self._lock:
            self._supports_binary_by_server[scope_key] = supports_binary
            self._supports_binary_by_server[srv] = supports_binary
            self._resolve_or_seed_entry_locked(
                srv,
                scope_key,
                seed_if_missing=bool(supports_binary is True),
                supports_binary=supports_binary,
            )

    def trigger_check_async(
        self,
        server_url: str = "",
        force: bool = False,
        *,
        account_id: str = "",
        studio_url: str = "",
    ) -> None:
        now = time.time()
        with self._lock:
            if self._checking:
                return
            last_checked = float(self._state.get("last_checked_at") or 0.0)
            if not force:
                if (now - self._last_fetch_attempt) < 45.0:
                    return
                if last_checked > 0 and (now - last_checked) < self.CHECK_INTERVAL_SEC:
                    return
            self._checking = True
            self._last_fetch_attempt = now

        def _worker() -> None:
            try:
                self.check_remote_sync(
                    server_url=server_url,
                    account_id=account_id,
                    studio_url=studio_url,
                )
            finally:
                with self._lock:
                    self._checking = False

        threading.Thread(target=_worker, daemon=True, name="gc-container-sync").start()

    @staticmethod
    def _parse_atom_latest(atom_xml: str) -> tuple[str, str, str]:
        root = ET.fromstring(atom_xml)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entry = root.find("atom:entry", ns) or root.find("entry")
        if entry is None:
            return "", "", ""
        id_el = entry.find("atom:id", ns)
        if id_el is None:
            id_el = entry.find("id")
        title_el = entry.find("atom:title", ns)
        if title_el is None:
            title_el = entry.find("title")
        upd_el = entry.find("atom:updated", ns)
        if upd_el is None:
            upd_el = entry.find("updated")
        raw_id = (id_el.text or "").strip() if id_el is not None else ""
        sha_m = re.search(r"([0-9a-f]{7,40})$", raw_id, re.IGNORECASE)
        sha = sha_m.group(1) if sha_m else ""
        title = " ".join(((title_el.text or "") if title_el is not None else "").split())
        updated = (upd_el.text or "").strip() if upd_el is not None else ""
        return sha, title, updated

    @staticmethod
    def _fetch_commit_changed_files(sha: str, headers: dict[str, str]) -> list[str]:
        if not sha:
            return []
        url = f"{CONTAINER_REPO_URL}/commit/{urllib.parse.quote(sha)}"
        try:
            resp = requests.get(url, headers=headers, timeout=9)
            if resp.status_code >= 400:
                return []
            html_txt = resp.text or ""
            found: list[str] = []
            seen: set[str] = set()
            for pat in (
                r"data-path=\"([^\"]+)\"",
                r"<a[^>]+class=\"Link--primary[^\"]*\"[^>]+title=\"([^\"]+)\"",
                r"aria-label=\"Toggle diff for ([^\"]+)\"",
            ):
                for m in re.findall(pat, html_txt):
                    rel = str(m or "").strip().lstrip("/")
                    if is_relevant_container_file(rel) and rel not in seen:
                        seen.add(rel)
                        found.append(rel)
            return found
        except Exception:
            return []

    def check_remote_sync(
        self,
        server_url: str = "",
        *,
        account_id: str = "",
        studio_url: str = "",
    ) -> dict[str, Any]:
        configure_system_ssl()
        headers = {
            "User-Agent": f"GeminiControl/{APP_VERSION} (Windows)",
            "Accept": "application/atom+xml,application/xml,text/html,*/*",
        }
        try:
            resp = requests.get(CONTAINER_ATOM_URL, headers=headers, timeout=9)
            if resp.status_code >= 400:
                return {"success": False, "error": f"HTTP {resp.status_code}"}
            sha, title, updated = self._parse_atom_latest(resp.text)
            if not sha:
                return {"success": False, "error": "No commit SHA found"}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

        with self._lock:
            prev_sha = str(self._state.get("latest_sha") or "").strip()
            existing_files = list(self._state.get("latest_files") or [])

        files = existing_files
        if sha != prev_sha or not files:
            fetched_files = self._fetch_commit_changed_files(sha, headers)
            files = fetched_files if fetched_files else list(FALLBACK_CONTAINER_FILES)

        srv, scope_key = _make_scope_key(server_url, account_id, studio_url)
        with self._lock:
            self._state["last_checked_at"] = time.time()
            self._state["latest_sha"] = sha
            self._state["latest_title"] = title
            self._state["latest_updated"] = updated
            self._state["latest_files"] = files
            if not str(self._state.get("machine_baseline_sha") or "").strip():
                self._state["machine_baseline_sha"] = sha
            if srv:
                sup_bin = self._supports_binary_by_server.get(scope_key)
                if sup_bin is None:
                    sup_bin = self._supports_binary_by_server.get(srv)
                self._resolve_or_seed_entry_locked(
                    srv,
                    scope_key,
                    seed_if_missing=bool(sup_bin is True),
                    supports_binary=sup_bin,
                )
            self._save_state()

        return {
            "success": True,
            "latest_sha": sha,
            "latest_title": title,
            "latest_files": files,
        }

    def ack_update(
        self,
        server_url: str,
        sha: str = "",
        *,
        account_id: str = "",
        studio_url: str = "",
    ) -> dict[str, Any]:
        srv, scope_key = _make_scope_key(server_url, account_id, studio_url)
        with self._lock:
            latest_sha = str(self._state.get("latest_sha") or "").strip()
            target_sha = str(sha or latest_sha or "manual_ack").strip()
            if srv:
                servers = self._state.setdefault("servers", {})
                entry = servers.setdefault(scope_key, {})
                if not entry.get("baseline_sha"):
                    entry["baseline_sha"] = str(self._state.get("machine_baseline_sha") or latest_sha or target_sha).strip()
                entry["acked_sha"] = latest_sha or target_sha
                entry["acked_raw_sha"] = target_sha
                entry["acked_at"] = time.time()
                if account_id:
                    entry["account_id"] = str(account_id).strip()
                app_id = _extract_app_id(studio_url)
                if app_id:
                    entry["app_id"] = app_id
                self._save_state()
            self._log(f"עדכון קונטינר אושר ע\"י הסוכן ({target_sha[:8]})")
            return {
                "success": True,
                "server_url": srv,
                "scope_key": scope_key,
                "acked_sha": latest_sha or target_sha,
            }

    def get_pending_directive(
        self,
        server_url: str,
        *,
        account_id: str = "",
        studio_url: str = "",
    ) -> str | None:
        srv, scope_key = _make_scope_key(server_url, account_id, studio_url)
        if not srv:
            return None
        with self._lock:
            latest_sha = str(self._state.get("latest_sha") or "").strip()
            latest_title = str(self._state.get("latest_title") or "").strip()
            files = list(self._state.get("latest_files") or FALLBACK_CONTAINER_FILES)
            sup_bin = self._supports_binary_by_server.get(scope_key)
            if sup_bin is None:
                sup_bin = self._supports_binary_by_server.get(srv)
            entry = self._resolve_or_seed_entry_locked(
                srv,
                scope_key,
                seed_if_missing=True,
                supports_binary=sup_bin,
            )

        if not latest_sha:
            if sup_bin is False:
                latest_sha = "upgrade-v2"
            else:
                return None

        acked_sha = str((entry or {}).get("acked_sha") or "").strip()
        acked_raw = str((entry or {}).get("acked_raw_sha") or "").strip()
        baseline_sha = str((entry or {}).get("baseline_sha") or "").strip()

        if acked_sha and (acked_sha == latest_sha or acked_raw == latest_sha):
            return None
        if sup_bin is False:
            if acked_sha == latest_sha or acked_raw == "upgrade-v2":
                return None
        elif entry is None:
            return None
        elif baseline_sha == latest_sha or acked_sha == latest_sha:
            return None

        short_sha = latest_sha[:8]
        rel_lines = "\n".join(
            f"- {f}  ({CONTAINER_RAW_BASE}/{f})" for f in files[:12]
        )
        title_line = f" ({latest_title})" if latest_title else ""
        ack_json = json.dumps({"action": "command_ack", "params": {"container_updated": True, "sha": latest_sha}}, separators=(",", ":"))
        return (
            f"[עדכון קבצי קונטינר זמין — {CONTAINER_REPO_URL} @ {short_sha}{title_line}]\n"
            "זוהו עדכונים בפרויקט הקונטינר ב-GitHub. יש לבדוק ולעדכן בקונטינר רק את הקבצים הרלוונטיים הבאים:\n"
            f"{rel_lines}\n"
            "אזהרה חשובה: אם קיימות בקובצי הקונטינר הנחיות מותאמות אישית של המשתמש, הגדרות ייחודיות או תוספות מקומיות (כגון ב-AGENTS.md, server.ts וכדומה) — חובה לשמור עליהן ולמזג בזהירות מבלי לדרוס אותן.\n"
            "לאחר שתשווה ותעדכן את הקבצים הנדרשים (או אם הם כבר מעודכנים), שלח אישור קבוע כדי להפסיק תזכורת זו:\n"
            f"node scripts/pc.cjs \x27{ack_json}\x27"
        )
