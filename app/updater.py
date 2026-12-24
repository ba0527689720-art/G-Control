# -*- coding: utf-8 -*-
"""GitHub Releases auto-updater for Gemini Control."""

from __future__ import annotations

import html as _html
import os
import re
import subprocess
import urllib.parse
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests

from .config import APP_VERSION, UPDATE_URL, UPDATE_WEB_LATEST_URL, configure_system_ssl

configure_system_ssl()


def parse_version_tuple(version_str: str) -> tuple[int, ...]:
    raw = str(version_str or "").strip()
    if raw.lower().startswith("v"):
        raw = raw[1:].strip()
    core = re.split(r"[-+]", raw, maxsplit=1)[0]
    nums = [int(part) for part in re.findall(r"\d+", core)]
    return tuple(nums) if nums else (0,)


def is_newer_version(candidate_version: str, current_version: str = APP_VERSION) -> bool:
    cand = list(parse_version_tuple(candidate_version))
    curr = list(parse_version_tuple(current_version))
    max_len = max(len(cand), len(curr))
    cand.extend([0] * (max_len - len(cand)))
    curr.extend([0] * (max_len - len(curr)))
    return tuple(cand) > tuple(curr)


def _pick_exe_asset(assets: list[dict[str, Any]]) -> dict[str, Any] | None:
    exe_assets: list[dict[str, Any]] = []
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        dl_url = str(item.get("browser_download_url") or "").strip()
        if not dl_url:
            continue
        if name.lower().endswith(".exe") or dl_url.lower().split("?", 1)[0].endswith(".exe"):
            exe_assets.append(item)
    if not exe_assets:
        return None
    for item in exe_assets:
        nl = str(item.get("name") or "").lower()
        if "setup" in nl and "geminicontrol" in nl:
            return item
    for item in exe_assets:
        if "setup" in str(item.get("name") or "").lower():
            return item
    return exe_assets[0]


def _sanitize_filename(name: str, fallback: str = "Setup_GeminiControl.exe") -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "").strip())
    if not clean or not clean.lower().endswith(".exe"):
        return fallback
    return clean


class UpdateManager:
    """Checks GitHub Releases, downloads installer .exe to TEMP, and triggers clean upgrade."""

    def __init__(self, log_fn: Callable[[str], None] | None = None):
        self._log_fn = log_fn
        self._lock = threading.Lock()
        self._last_check: dict[str, Any] = {
            "success": True,
            "current_version": APP_VERSION,
            "latest_version": APP_VERSION,
            "update_available": False,
            "up_to_date": True,
            "release_name": "",
            "release_notes": "",
            "download_url": "",
            "asset_name": "",
            "asset_size": 0,
            "html_url": "",
            "checked_at": 0.0,
            "message": "אתה על הגרסה העדכנית",
        }
        self._download_state: dict[str, Any] = {
            "status": "idle",  # idle | downloading | ready | launching | error
            "percent": 0,
            "bytes_downloaded": 0,
            "total_bytes": 0,
            "file_path": "",
            "version": "",
            "error": "",
        }
        self._dl_thread: threading.Thread | None = None

    def _log(self, msg: str) -> None:
        if callable(self._log_fn):
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "success": True,
                "current_version": APP_VERSION,
                "update_url": UPDATE_URL,
                **dict(self._last_check),
                "download": dict(self._download_state),
            }

    def _check_via_github_web(self) -> dict[str, Any] | None:
        """Fallback using github.com web HTML/redirect (bypasses api.github.com 60/hr IP rate limit)."""
        headers = {
            "User-Agent": f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) GeminiControl/{APP_VERSION}",
            "Accept": "text/html,application/xhtml+xml",
        }
        try:
            resp = requests.get(UPDATE_WEB_LATEST_URL, headers=headers, timeout=9, allow_redirects=True)
            if resp.status_code >= 400:
                return None
            final_url = str(resp.url or "")
            html_text = str(resp.text or "")
            tag_match = re.search(r"/releases/tag/([^/?#\"<>]+)", final_url)
            if not tag_match:
                tag_match = re.search(r"/releases/tag/([^/?#\"<>]+)", html_text)
            if not tag_match:
                return None
            tag_name = urllib.parse.unquote(tag_match.group(1)).strip()
            if not tag_name or tag_name.lower() in ("new", "latest"):
                return None
            repo_base = UPDATE_WEB_LATEST_URL.rsplit("/releases/latest", 1)[0]
            assets: list[dict[str, Any]] = []
            for href in re.findall(r'href=["\u0027]([^"\u0027]+/releases/download/[^"\u0027]+\.exe)["\u0027]', html_text, re.IGNORECASE):
                full = ("https://github.com" + href) if href.startswith("/") else href
                name = urllib.parse.unquote(full.split("?", 1)[0].rsplit("/", 1)[-1])
                assets.append({"name": name, "browser_download_url": full, "size": 0})
            if not assets:
                exp_url = f"{repo_base}/releases/expanded_assets/{urllib.parse.quote(tag_name)}"
                try:
                    exp_resp = requests.get(exp_url, headers=headers, timeout=9)
                    if exp_resp.status_code == 200:
                        for href in re.findall(r'href=["\u0027]([^"\u0027]+/releases/download/[^"\u0027]+\.exe)["\u0027]', exp_resp.text, re.IGNORECASE):
                            full = ("https://github.com" + href) if href.startswith("/") else href
                            name = urllib.parse.unquote(full.split("?", 1)[0].rsplit("/", 1)[-1])
                            assets.append({"name": name, "browser_download_url": full, "size": 0})
                except Exception:
                    pass
            if not assets:
                return None
            body_txt = ""
            body_m = re.search(r'<div[^>]*class=["\u0027][^"\u0027]*markdown-body[^"\u0027]*["\u0027][^>]*>(.*?)</div>', html_text, re.IGNORECASE | re.DOTALL)
            if body_m:
                raw_inner = re.sub(r"<br\s*/?>|</p>|</li>", "\n", body_m.group(1), flags=re.IGNORECASE)
                raw_inner = re.sub(r"<[^>]+>", "", raw_inner)
                body_txt = _html.unescape(raw_inner).strip()
            return {
                "tag_name": tag_name,
                "name": tag_name,
                "body": body_txt,
                "html_url": f"{repo_base}/releases/tag/{urllib.parse.quote(tag_name)}",
                "assets": assets,
            }
        except Exception:
            return None

    def check_for_updates(self, manual: bool = False) -> dict[str, Any]:
        configure_system_ssl()
        headers = {
            "User-Agent": f"GeminiControl/{APP_VERSION} (Windows)",
            "Accept": "application/vnd.github+json",
        }
        silent_uptodate = {
            "success": True,
            "current_version": APP_VERSION,
            "latest_version": APP_VERSION,
            "tag_name": f"v{APP_VERSION}",
            "update_available": False,
            "up_to_date": True,
            "release_name": "",
            "release_notes": "",
            "download_url": "",
            "asset_name": "",
            "asset_size": 0,
            "html_url": "",
            "checked_at": time.time(),
            "message": "אתה על הגרסה העדכנית",
        }
        data: dict[str, Any] | None = None
        try:
            resp = requests.get(UPDATE_URL, headers=headers, timeout=8)
            if resp.status_code == 200:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    data = parsed
            elif resp.status_code == 404:
                data = None
        except Exception:
            data = None

        if data is None:
            data = self._check_via_github_web()
        if not isinstance(data, dict):
            with self._lock:
                self._last_check = dict(silent_uptodate)
            return self.get_status()

        tag_name = str(data.get("tag_name") or "").strip()
        clean_ver = tag_name.lstrip("vV").strip() or APP_VERSION
        body = str(data.get("body") or "").strip()
        rel_name = str(data.get("name") or tag_name or clean_ver).strip()
        html_url = str(data.get("html_url") or "").strip()
        assets = data.get("assets") if isinstance(data.get("assets"), list) else []
        exe_asset = _pick_exe_asset(assets)
        dl_url = str((exe_asset or {}).get("browser_download_url") or "").strip()
        asset_name = str((exe_asset or {}).get("name") or "").strip()
        asset_size = int((exe_asset or {}).get("size") or 0)

        has_newer = is_newer_version(tag_name or clean_ver, APP_VERSION) and bool(dl_url)
        result = {
            "success": True,
            "current_version": APP_VERSION,
            "latest_version": clean_ver,
            "tag_name": tag_name or f"v{clean_ver}",
            "update_available": bool(has_newer),
            "up_to_date": not bool(has_newer),
            "release_name": rel_name,
            "release_notes": body,
            "download_url": dl_url,
            "asset_name": asset_name,
            "asset_size": asset_size,
            "html_url": html_url,
            "checked_at": time.time(),
            "message": f"קיימת גרסה חדשה: v{clean_ver}" if has_newer else "אתה על הגרסה העדכנית",
        }
        with self._lock:
            self._last_check = dict(result)
        if manual or has_newer:
            self._log(result["message"])
        return self.get_status()

    def start_download(self) -> dict[str, Any]:
        with self._lock:
            if self._download_state.get("status") == "downloading":
                return self.get_status()
            dl_url = str(self._last_check.get("download_url") or "").strip()
            ver = str(self._last_check.get("latest_version") or "").strip()
            asset_name = str(self._last_check.get("asset_name") or "").strip()
            expected_size = int(self._last_check.get("asset_size") or 0)

        if not dl_url:
            checked = self.check_for_updates(manual=True)
            dl_url = str(checked.get("download_url") or "").strip()
            ver = str(checked.get("latest_version") or "").strip()
            asset_name = str(checked.get("asset_name") or "").strip()
            expected_size = int(checked.get("asset_size") or 0)

        if not dl_url:
            return {"success": False, "error": "לא נמצא קובץ התקנה (.exe) להורדה בגרסה זו", **self.get_status()}

        tmp_root = Path(tempfile.gettempdir()) / "GeminiControl_Updates"
        tmp_root.mkdir(parents=True, exist_ok=True)
        fname = _sanitize_filename(asset_name or f"Setup_GeminiControl_v{ver or APP_VERSION}.exe")
        dest_path = (tmp_root / fname).resolve()

        with self._lock:
            self._download_state = {
                "status": "downloading",
                "percent": 0,
                "bytes_downloaded": 0,
                "total_bytes": expected_size,
                "file_path": str(dest_path),
                "version": ver,
                "error": "",
            }

        def _worker() -> None:
            headers = {
                "User-Agent": f"GeminiControl/{APP_VERSION} (Windows)",
                "Accept": "application/octet-stream",
            }
            part_path = dest_path.with_suffix(".exe.part")
            try:
                with requests.get(dl_url, headers=headers, stream=True, timeout=(10, 120), allow_redirects=True) as resp:
                    resp.raise_for_status()
                    hdr_len = int(resp.headers.get("Content-Length") or 0)
                    total = hdr_len if hdr_len > 0 else expected_size
                    downloaded = 0
                    with open(part_path, "wb") as fp:
                        for chunk in resp.iter_content(chunk_size=65536):
                            if not chunk:
                                continue
                            fp.write(chunk)
                            downloaded += len(chunk)
                            pct = int((downloaded * 100) / total) if total > 0 else 0
                            with self._lock:
                                self._download_state["bytes_downloaded"] = downloaded
                                self._download_state["total_bytes"] = total
                                self._download_state["percent"] = min(99, max(0, pct))
                if part_path.exists():
                    if dest_path.exists():
                        try:
                            dest_path.unlink()
                        except Exception:
                            pass
                    part_path.replace(dest_path)
                if not dest_path.exists() or dest_path.stat().st_size <= 0:
                    raise RuntimeError("קובץ ההתקנה שהורד ריק או פגום")
                with self._lock:
                    self._download_state["status"] = "ready"
                    self._download_state["percent"] = 100
                    self._download_state["bytes_downloaded"] = dest_path.stat().st_size
                    self._download_state["total_bytes"] = dest_path.stat().st_size
                    self._download_state["file_path"] = str(dest_path)
                self._log(f"העדכון v{ver} הורד בהצלחה אל {dest_path}")
            except Exception as exc:
                try:
                    if part_path.exists():
                        part_path.unlink()
                except Exception:
                    pass
                with self._lock:
                    self._download_state["status"] = "error"
                    self._download_state["error"] = f"שגיאה בהורדת העדכון: {exc}"
                self._log(f"שגיאה בהורדת עדכון: {exc}")

        self._dl_thread = threading.Thread(target=_worker, daemon=True, name="gc-update-dl")
        self._dl_thread.start()
        return self.get_status()

    def install_downloaded(self, shutdown_callback: Callable[[], None] | None = None) -> dict[str, Any]:
        with self._lock:
            file_str = str(self._download_state.get("file_path") or "").strip()
            status = str(self._download_state.get("status") or "")
        if status == "downloading":
            return {"success": False, "error": "הורדת העדכון עדיין בעיצומה"}
        if not file_str or not Path(file_str).exists():
            return {"success": False, "error": "קובץ ההתקנה לא נמצא — יש להוריד את העדכון תחילה"}

        installer_path = Path(file_str).resolve()
        try:
            popen_kw: dict[str, Any] = {
                "cwd": str(installer_path.parent),
                "close_fds": True,
            }
            if sys.platform == "win32":
                flags = 0
                flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                flags |= getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                popen_kw["creationflags"] = flags
            subprocess.Popen([str(installer_path), "/CLOSEAPPLICATIONS", "/GCUPDATE"], **popen_kw)
        except Exception as exc:
            return {"success": False, "error": f"כשל בהפעלת קובץ ההתקנה: {exc}"}

        with self._lock:
            self._download_state["status"] = "launching"
        self._log("מפעיל מתקין שדרוג וסוגר את התוכנה בצורה נקייה...")

        def _exit_soon() -> None:
            time.sleep(0.35)
            try:
                if callable(shutdown_callback):
                    shutdown_callback()
            except Exception:
                pass
            time.sleep(0.35)
            os._exit(0)

        threading.Thread(target=_exit_soon, daemon=True, name="gc-update-exit").start()
        return {"success": True, "launching": True, "installer_path": str(installer_path)}
