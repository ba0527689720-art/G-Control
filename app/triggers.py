# -*- coding: utf-8 -*-
"""Autonomous Scheduler & Webhook Trigger Engine for Gemini Control."""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import ServerConfig


_DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_HE_DAY_TO_PY = {
    "mon": 0, "monday": 0, "ב": 0, "שני": 0,
    "tue": 1, "tuesday": 1, "ג": 1, "שלישי": 1,
    "wed": 2, "wednesday": 2, "ד": 2, "רביעי": 2,
    "thu": 3, "thursday": 3, "ה": 3, "חמישי": 3,
    "fri": 4, "friday": 4, "ו": 4, "שישי": 4,
    "sat": 5, "saturday": 5, "ש": 5, "שבת": 5,
    "sun": 6, "sunday": 6, "א": 6, "ראשון": 6,
}


def _now_iso(ts: float | None = None) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _parse_local_datetime(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e12 else v
    s = str(val).strip()
    if not s:
        return None
    try:
        num = float(s)
        return num / 1000.0 if num > 1e12 else num
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s[:len(fmt) + 2], fmt).timestamp()
        except Exception:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _normalize_trigger_type(raw: Any) -> str:
    t = str(raw or "interval").strip().lower()
    if t in ("daily", "daily_time", "cron", "weekly"):
        return "daily"
    if t in ("one_shot", "oneshot", "once", "delayed"):
        return "one_shot"
    if t in ("webhook", "hook", "http"):
        return "webhook"
    return "interval"


def _normalize_chat_mode(raw: Any) -> str:
    m = str(raw or "existing").strip().lower()
    if m in ("new_then_continue", "create_once_then_continue", "sticky_new", "once_then_continue"):
        return "new_then_continue"
    if m in ("always_new", "new_chat", "new"):
        return "always_new"
    return "existing"


def _normalize_days(raw_days: Any) -> list[str]:
    if not raw_days or raw_days == "all":
        return ["all"]
    if isinstance(raw_days, str):
        raw_days = [x.strip() for x in raw_days.split(",") if x.strip()]
    if not isinstance(raw_days, list):
        return ["all"]
    cleaned = [str(d).strip().lower() for d in raw_days if str(d).strip()]
    if not cleaned or "all" in cleaned:
        return ["all"]
    out: list[str] = []
    for d in cleaned:
        py_idx = _HE_DAY_TO_PY.get(d)
        if py_idx is not None:
            k = _DAY_KEYS[py_idx]
            if k not in out:
                out.append(k)
    return out or ["all"]


def compute_next_run_ts(trg: dict[str, Any], *, now: float | None = None, after_run: bool = False) -> float | None:
    if not trg.get("enabled", True):
        return None
    ttype = _normalize_trigger_type(trg.get("trigger_type"))
    if ttype == "webhook":
        return None

    now_ts = time.time() if now is None else float(now)
    sched = trg.get("schedule") if isinstance(trg.get("schedule"), dict) else {}

    if ttype == "one_shot":
        if after_run:
            return None
        explicit = _parse_local_datetime(sched.get("run_at") or sched.get("timestamp"))
        if explicit is not None:
            return explicit
        delay_sec = sched.get("delay_seconds")
        if delay_sec is None and sched.get("delay_minutes") is not None:
            delay_sec = float(sched.get("delay_minutes")) * 60.0
        delay_val = max(5.0, float(delay_sec if delay_sec is not None else 60.0))
        return now_ts + delay_val

    if ttype == "interval":
        sec = sched.get("interval_seconds")
        if sec is not None and float(sec) > 0:
            step = max(10.0, float(sec))
        else:
            mins = float(sched.get("interval_minutes") or 30.0)
            step = max(10.0, mins * 60.0)
        return now_ts + step

    if ttype == "daily":
        hhmm = str(sched.get("time_hhmm") or sched.get("time") or "09:00").strip()
        m = re.match(r"^(\d{1,2})[:.](\d{2})$", hhmm)
        hour = min(23, max(0, int(m.group(1)))) if m else 9
        minute = min(59, max(0, int(m.group(2)))) if m else 0
        allowed_days = _normalize_days(sched.get("days"))
        now_dt = datetime.fromtimestamp(now_ts)
        base_day = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        for offset in range(0, 8):
            cand = base_day + timedelta(days=offset)
            if cand.timestamp() <= now_ts + (1.0 if after_run else 0.0):
                continue
            if "all" in allowed_days or _DAY_KEYS[cand.weekday()] in allowed_days:
                return cand.timestamp()
        return (base_day + timedelta(days=1)).timestamp()

    return None


class TriggerManager:
    """Thread-safe persistent trigger & webhook manager wired to StudioChatBridge."""

    def __init__(
        self,
        cfg: ServerConfig,
        chat_bridge: Any = None,
        *,
        account_pool: Any = None,
        is_execution_allowed_fn: Callable[[], str] | None = None,
        log_fn: Callable[[str], None] | None = None,
        cloud_wait_fn: Callable[[float], bool] | None = None,
        on_trigger_dispatched: Callable[[str, str, str], None] | None = None,
        dispatch_trigger_docked_fn: Callable[..., dict[str, Any]] | None = None,
    ):
        self.cfg = cfg
        self.account_pool = account_pool
        self._fallback_bridge = chat_bridge
        self._exec_state_fn = is_execution_allowed_fn or (lambda: "running")
        self._log = log_fn or (lambda _m: None)
        self._cloud_wait_fn = cloud_wait_fn
        self._on_trigger_dispatched = on_trigger_dispatched
        self._dispatch_docked_fn = dispatch_trigger_docked_fn
        self.store_path: Path = cfg.base_dir / "triggers.json"
        self._lock = threading.RLock()
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._triggers: list[dict[str, Any]] = []
        self._history: list[dict[str, Any]] = []
        self._active_runs: set[str] = set()
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self.store_path.exists():
                self._triggers = []
                self._history = []
                return
            try:
                raw = json.loads(self.store_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, list):
                    self._triggers = [self._sanitize_trigger(x) for x in raw if isinstance(x, dict)]
                    self._history = []
                elif isinstance(raw, dict):
                    self._triggers = [self._sanitize_trigger(x) for x in (raw.get("triggers") or []) if isinstance(x, dict)]
                    self._history = list(raw.get("history") or [])[:80]
            except Exception:
                self._triggers = []
                self._history = []

    def _save(self) -> None:
        with self._lock:
            self.cfg.base_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.store_path.with_suffix(".tmp")
            payload = {"triggers": self._triggers, "history": self._history[:80]}
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.store_path)

    def _sanitize_trigger(self, data: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
        now_ts = time.time()
        base = dict(existing) if existing else {}
        tid = str(data.get("id") or base.get("id") or f"trg_{secrets.token_hex(4)}").strip()
        ttype = _normalize_trigger_type(data.get("trigger_type") or data.get("kind") or base.get("trigger_type"))

        raw_sched = data.get("schedule") if isinstance(data.get("schedule"), dict) else dict(base.get("schedule") or {})
        for k in ("interval_minutes", "interval_seconds", "time_hhmm", "time", "days", "run_at", "delay_seconds", "delay_minutes"):
            if k in data and data[k] is not None:
                raw_sched[k] = data[k]
        if "time" in raw_sched and "time_hhmm" not in raw_sched:
            raw_sched["time_hhmm"] = raw_sched["time"]
        sched = {
            "interval_minutes": float(raw_sched.get("interval_minutes") or 30),
            "interval_seconds": float(raw_sched["interval_seconds"]) if raw_sched.get("interval_seconds") else None,
            "time_hhmm": str(raw_sched.get("time_hhmm") or "09:00").strip(),
            "days": _normalize_days(raw_sched.get("days")),
            "run_at": str(raw_sched.get("run_at") or "").strip(),
            "delay_seconds": float(raw_sched["delay_seconds"]) if raw_sched.get("delay_seconds") is not None else None,
        }

        raw_wh = data.get("webhook") if isinstance(data.get("webhook"), dict) else dict(base.get("webhook") or {})
        secret = str(data.get("webhook_secret") or raw_wh.get("secret") or "").strip()
        if not secret:
            secret = f"whk_{secrets.token_hex(12)}"
        append_payload = data.get("append_payload") if "append_payload" in data else raw_wh.get("append_payload", True)
        webhook_cfg = {
            "secret": secret,
            "append_payload": bool(append_payload),
        }

        raw_ct = data.get("chat_target") if isinstance(data.get("chat_target"), dict) else dict(base.get("chat_target") or {})
        ct_mode = _normalize_chat_mode(
            data.get("chat_mode") or raw_ct.get("mode") or ("new_then_continue" if data.get("new_then_continue") else None)
        )
        ct_title = str(
            data.get("chat_title")
            if "chat_title" in data
            else (data.get("chat_name") if "chat_name" in data else raw_ct.get("chat_title", ""))
        ).strip()
        if ct_mode == "existing" and not ct_title:
            ct_title = "__active__"
        bound_fp = str(raw_ct.get("bound_first_prompt") or "").strip()
        if ct_mode != "new_then_continue":
            bound_fp = ""
        chat_target = {
            "mode": ct_mode,
            "chat_title": ct_title,
            "bound_first_prompt": bound_fp,
            "bound_at": raw_ct.get("bound_at"),
        }

        enabled = bool(data.get("enabled", base.get("enabled", True)))
        trg: dict[str, Any] = {
            "id": tid,
            "name": str(data.get("name") or base.get("name") or "טריגר חדש").strip(),
            "enabled": enabled,
            "prompt": str(data.get("prompt") if "prompt" in data else base.get("prompt", "")).strip(),
            "trigger_type": ttype,
            "schedule": sched,
            "webhook": webhook_cfg,
            "account_id": self._resolve_account_id_input(
                data.get("account_id") if "account_id" in data else (data.get("account") if "account" in data else base.get("account_id", ""))
            ),
            "chat_target": chat_target,
            "created_at": float(base.get("created_at") or now_ts),
            "updated_at": now_ts,
            "last_run_at": base.get("last_run_at"),
            "next_run_at": base.get("next_run_at"),
            "run_count": int(base.get("run_count") or 0),
            "last_status": str(base.get("last_status") or "idle"),
            "last_error": str(base.get("last_error") or ""),
        }
        recalc_needed = (
            existing is None
            or any(k in data for k in ("trigger_type", "kind", "schedule", "interval_minutes", "interval_seconds", "time_hhmm", "time", "days", "run_at", "delay_seconds", "delay_minutes", "enabled"))
        )
        if recalc_needed:
            trg["next_run_at"] = compute_next_run_ts(trg, now=now_ts, after_run=False)
        elif not enabled or ttype == "webhook":
            trg["next_run_at"] = None
        return trg

    def _enrich_public(self, trg: dict[str, Any]) -> dict[str, Any]:
        item = json.loads(json.dumps(trg))
        tid = item["id"]
        sec = (item.get("webhook") or {}).get("secret", "")
        local_url = f"http://127.0.0.1:{self.cfg.port}/webhook/{tid}?token={sec}"
        cloud_base = str(getattr(self.cfg, "cloud_server_url", "") or "").strip().rstrip("/")
        cloud_url = f"{cloud_base}/api/webhook/{tid}?token={sec}" if cloud_base else ""
        item["local_webhook_url"] = local_url
        item["cloud_webhook_url"] = cloud_url
        acc_id = str(item.get("account_id") or "").strip()
        acc_name = "חשבון פעיל (דינמי)"
        if acc_id and self.account_pool is not None:
            acc_obj = self.account_pool.resolve_account(acc_id)
            if acc_obj:
                acc_name = str(acc_obj.get("name") or acc_id)
            else:
                acc_name = acc_id
        item["account_id"] = acc_id
        item["account_name"] = acc_name
        item["next_run_iso"] = _now_iso(item.get("next_run_at"))
        item["last_run_iso"] = _now_iso(item.get("last_run_at"))
        item["is_running_now"] = tid in self._active_runs
        return item

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_ev.clear()
            th = threading.Thread(target=self._scheduler_loop, daemon=True, name="trigger-scheduler")
            self._thread = th
        th.start()

    def stop(self) -> None:
        self._stop_ev.set()

    def _resolve_account_id_input(self, raw_acc: Any) -> str:
        s = str(raw_acc or "").strip()
        if not s or s == "__active__":
            return ""
        if self.account_pool is not None:
            acc = self.account_pool.resolve_account(s)
            if acc:
                return str(acc["id"])
        return s

    def _get_bridge(self, account_id: str | None = None, *, ensure_window: bool = False) -> Any:
        if self.account_pool is not None:
            return self.account_pool.get_bridge(account_id or None, ensure_window=ensure_window)
        return self._fallback_bridge

    def list_triggers(self, *, include_history: bool = True, account_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            items = [self._enrich_public(t) for t in self._triggers]
            hist = list(self._history[:40]) if include_history else []
        try:
            br = self._get_bridge(account_id, ensure_window=False)
        except Exception:
            br = self._get_bridge(None, ensure_window=False)
        chats = list(getattr(br, "history", []) or [])
        active_chat = str(getattr(br, "active_title", "") or "")
        if not chats and self.account_pool is not None:
            try:
                cached_h, cached_t = self.account_pool.get_cached_history(account_id)
                if cached_h:
                    chats = cached_h
                if not active_chat and cached_t:
                    active_chat = cached_t
            except Exception:
                pass
        accounts_list = []
        active_account_id = "default"
        if self.account_pool is not None:
            acc_info = self.account_pool.list_accounts()
            accounts_list = acc_info.get("accounts") or []
            active_account_id = acc_info.get("active_account_id") or "default"
        return {
            "success": True,
            "triggers": items,
            "count": len(items),
            "history": hist,
            "available_chats": chats,
            "active_chat_title": active_chat,
            "accounts": accounts_list,
            "active_account_id": active_account_id,
        }

    def _find_idx_locked(self, identifier: str) -> int:
        key = str(identifier or "").strip()
        if not key:
            return -1
        for i, t in enumerate(self._triggers):
            if t["id"] == key:
                return i
        kl = key.lower()
        for i, t in enumerate(self._triggers):
            if str(t.get("name") or "").strip().lower() == kl:
                return i
        return -1

    def get_trigger(self, identifier: str) -> dict[str, Any] | None:
        with self._lock:
            idx = self._find_idx_locked(identifier)
            if idx < 0:
                return None
            return self._enrich_public(self._triggers[idx])

    def create_trigger(self, data: dict[str, Any]) -> dict[str, Any]:
        prompt = str(data.get("prompt") or "").strip()
        if not prompt:
            return {"success": False, "error": "יש להזין תוכן הודעה / משימה לטריגר"}
        with self._lock:
            trg = self._sanitize_trigger(data)
            self._triggers.insert(0, trg)
            self._save()
            out = self._enrich_public(trg)
        self._log(f"נוצר טריגר חדש: {trg['name']} ({trg['trigger_type']})")
        return {"success": True, "trigger": out}

    def update_trigger(self, identifier: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            idx = self._find_idx_locked(identifier)
            if idx < 0:
                return {"success": False, "error": f"הטריגר לא נמצא: {identifier}"}
            cur = self._triggers[idx]
            updated = self._sanitize_trigger(patch, existing=cur)
            if not updated.get("prompt"):
                return {"success": False, "error": "הודעת הטריגר לא יכולה להיות ריקה"}
            self._triggers[idx] = updated
            self._save()
            out = self._enrich_public(updated)
        self._log(f"עודכן טריגר: {updated['name']}")
        return {"success": True, "trigger": out}

    def delete_trigger(self, identifier: str) -> dict[str, Any]:
        with self._lock:
            idx = self._find_idx_locked(identifier)
            if idx < 0:
                return {"success": False, "error": f"הטריגר לא נמצא: {identifier}"}
            removed = self._triggers.pop(idx)
            self._save()
        self._log(f"נמחק טריגר: {removed.get('name', identifier)}")
        return {"success": True, "deleted_id": removed["id"], "name": removed.get("name", "")}

    def toggle_trigger(self, identifier: str, enabled: bool | None = None) -> dict[str, Any]:
        with self._lock:
            idx = self._find_idx_locked(identifier)
            if idx < 0:
                return {"success": False, "error": f"הטריגר לא נמצא: {identifier}"}
            trg = self._triggers[idx]
            new_val = (not bool(trg.get("enabled", True))) if enabled is None else bool(enabled)
            trg["enabled"] = new_val
            trg["updated_at"] = time.time()
            trg["next_run_at"] = compute_next_run_ts(trg, now=time.time(), after_run=False) if new_val else None
            self._save()
            out = self._enrich_public(trg)
        state_word = "הופעל" if new_val else "הושהה"
        self._log(f"טריגר {out['name']} {state_word}")
        return {"success": True, "trigger": out}

    def reset_bound_chat(self, identifier: str) -> dict[str, Any]:
        with self._lock:
            idx = self._find_idx_locked(identifier)
            if idx < 0:
                return {"success": False, "error": f"הטריגר לא נמצא: {identifier}"}
            trg = self._triggers[idx]
            ct = trg.setdefault("chat_target", {})
            ct["chat_title"] = ""
            ct["bound_first_prompt"] = ""
            ct["bound_at"] = None
            trg["updated_at"] = time.time()
            self._save()
            out = self._enrich_public(trg)
        self._log(f"אופסה השיחה המקושרת עבור טריגר: {out['name']}")
        return {"success": True, "trigger": out}

    def regenerate_webhook_secret(self, identifier: str) -> dict[str, Any]:
        with self._lock:
            idx = self._find_idx_locked(identifier)
            if idx < 0:
                return {"success": False, "error": f"הטריגר לא נמצא: {identifier}"}
            trg = self._triggers[idx]
            trg.setdefault("webhook", {})["secret"] = f"whk_{secrets.token_hex(12)}"
            trg["updated_at"] = time.time()
            self._save()
            out = self._enrich_public(trg)
        return {"success": True, "trigger": out}

    def get_history(self, limit: int = 40) -> dict[str, Any]:
        with self._lock:
            return {"success": True, "history": list(self._history[: max(1, min(int(limit), 80))])}

    def _render_prompt(self, trg: dict[str, Any], payload: Any = None) -> str:
        raw_prompt = str(trg.get("prompt") or "").strip()
        now_dt = datetime.now()
        payload_text = ""
        msg_val = ""
        extra_vars: dict[str, str] = {}

        if isinstance(payload, dict):
            msg_val = str(payload.get("message") or payload.get("text") or payload.get("prompt") or payload.get("body") or "").strip()
            for k, v in payload.items():
                if isinstance(v, (str, int, float, bool)):
                    extra_vars[str(k)] = str(v)
            clean_dict = {k: v for k, v in payload.items() if k != "token"}
            if clean_dict:
                payload_text = json.dumps(clean_dict, ensure_ascii=False, indent=2)
        elif payload is not None and str(payload).strip():
            payload_text = str(payload).strip()
            msg_val = payload_text

        rendered = raw_prompt
        replacements = {
            "{{trigger_name}}": str(trg.get("name") or ""),
            "{{timestamp}}": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "{{date}}": now_dt.strftime("%Y-%m-%d"),
            "{{time}}": now_dt.strftime("%H:%M:%S"),
            "{{payload}}": payload_text,
            "{{message}}": msg_val or payload_text,
            "{{text}}": msg_val or payload_text,
        }
        for k, v in extra_vars.items():
            replacements[f"{{{{{k}}}}}"] = v

        had_payload_var = any(tag in rendered for tag in ("{{payload}}", "{{message}}", "{{text}}"))
        for k, v in replacements.items():
            if k in rendered:
                rendered = rendered.replace(k, v)

        append_flag = bool((trg.get("webhook") or {}).get("append_payload", True))
        if payload_text and not had_payload_var and append_flag:
            rendered = f"{rendered}\n\n[נתוני Webhook שהתקבלו]:\n{payload_text}"
        return rendered.strip()

    def _execute_worker(self, tid: str, payload: Any, source: str) -> dict[str, Any]:
        with self._lock:
            idx = self._find_idx_locked(tid)
            if idx < 0:
                return {"success": False, "error": "Trigger deleted"}
            trg = self._triggers[idx]
            trg_name = str(trg.get("name") or tid)
            trg_acc_id = str(trg.get("account_id") or "").strip()
            ct = dict(trg.get("chat_target") or {})
            prompt_to_send = self._render_prompt(trg, payload)
            trg["last_status"] = "running"
            trg["last_error"] = ""
            self._active_runs.add(tid)
            self._save()

        self._log(f"מפעיל טריגר ({source}): {trg_name}")

        def _on_bound(new_title: str, first_prompt: str) -> None:
            with self._lock:
                i2 = self._find_idx_locked(tid)
                if i2 < 0:
                    return
                t2 = self._triggers[i2]
                ct2 = t2.setdefault("chat_target", {})
                if new_title:
                    ct2["chat_title"] = new_title
                if first_prompt and not ct2.get("bound_first_prompt"):
                    ct2["bound_first_prompt"] = first_prompt
                if not ct2.get("bound_at"):
                    ct2["bound_at"] = time.time()
                t2["updated_at"] = time.time()
                self._save()
                if new_title:
                    self._log(f"טריגר {t2['name']} קושר לשיחה קבועה: {new_title}")

        try:
            target_acc_id = trg_acc_id
            if trg_acc_id and self.account_pool is not None:
                try:
                    if trg_acc_id != self.account_pool.active_account_id:
                        sw = self.account_pool.switch_account(trg_acc_id, ensure_window=True)
                        if sw.get("success"):
                            sw_name = str((sw.get("account") or {}).get("name") or trg_acc_id)
                            self._log(f"טריגר {trg_name}: מעביר את הצ׳אט לפרופיל {sw_name}")
                            if sw.get("cloud_reconnecting") and self._cloud_wait_fn is not None:
                                try:
                                    self._cloud_wait_fn(5.0)
                                except Exception:
                                    pass
                except Exception as sw_exc:
                    self._log(f"שגיאה בהחלפת פרופיל בטריגר {trg_name}: {sw_exc}")
            elif self.account_pool is not None:
                target_acc_id = self.account_pool.active_account_id

            target_app_url = ""
            if self.account_pool is not None:
                acc_obj = self.account_pool.resolve_account(trg_acc_id or None)
                if acc_obj:
                    target_app_url = str(acc_obj.get("studio_url") or "").strip()
                    target_acc_id = str(acc_obj.get("id") or target_acc_id or "default")

            # Prefer sending directly into the live docked chat WebView2 (works even when hidden in tray!)
            # so the trigger message and reply appear right inside the chat the user actually watches.
            res: dict[str, Any] | None = None
            used_docked = False
            if self._dispatch_docked_fn is not None:
                try:
                    d_res = self._dispatch_docked_fn(
                        target_acc_id or "default",
                        prompt_to_send,
                        chat_mode=str(ct.get("mode") or "existing"),
                        chat_title=str(ct.get("chat_title") or ""),
                        bound_first_prompt=str(ct.get("bound_first_prompt") or ""),
                        on_bound_chat=_on_bound,
                    )
                    if isinstance(d_res, dict) and d_res.get("handled"):
                        res = d_res
                        used_docked = True
                except Exception as d_exc:
                    self._log(f"מעבר לגיבוי רקע בטריגר {trg_name}: {d_exc}")

            if res is None:
                bridge = self._get_bridge(trg_acc_id or None, ensure_window=True)
                res = bridge.dispatch_trigger_prompt(
                    prompt_to_send,
                    chat_mode=str(ct.get("mode") or "existing"),
                    chat_title=str(ct.get("chat_title") or ""),
                    bound_first_prompt=str(ct.get("bound_first_prompt") or ""),
                    on_bound_chat=_on_bound,
                    target_app_url=target_app_url,
                )

            ok = bool(res.get("success"))
            err = "" if ok else str(res.get("error") or "הפעלת הצ׳אט נכשלה")
            if ok and not used_docked and self._on_trigger_dispatched is not None:
                sel_title = str(res.get("selected_chat_title") or ct.get("chat_title") or "").strip()
                c_mode = str(res.get("chat_mode") or ct.get("mode") or "existing").strip()
                threading.Thread(
                    target=self._on_trigger_dispatched,
                    args=(target_acc_id or "default", sel_title, c_mode),
                    daemon=True,
                    name=f"trg-dock-sync-{tid}",
                ).start()
        except Exception as exc:
            ok = False
            err = str(exc)

        finished_at = time.time()
        with self._lock:
            self._active_runs.discard(tid)
            i3 = self._find_idx_locked(tid)
            if i3 >= 0:
                t3 = self._triggers[i3]
                t3["last_run_at"] = finished_at
                t3["run_count"] = int(t3.get("run_count") or 0) + 1
                t3["last_status"] = "success" if ok else "error"
                t3["last_error"] = err
                t3["updated_at"] = finished_at
            self._history.insert(0, {
                "id": f"run_{int(finished_at * 1000)}_{secrets.token_hex(2)}",
                "trigger_id": tid,
                "trigger_name": trg_name,
                "source": source,
                "status": "success" if ok else "error",
                "error": err,
                "ran_at": finished_at,
                "ran_at_iso": _now_iso(finished_at),
                "prompt_preview": prompt_to_send[:140],
            })
            self._history = self._history[:80]
            self._save()

        if ok:
            self._log(f"טריגר הושלם ונשלח לצ׳אט: {trg_name}")
        else:
            self._log(f"שגיאה בהפעלת טריגר {trg_name}: {err}")
        return {"success": ok, "trigger_id": tid, "trigger_name": trg_name, "error": err}

    def run_trigger(self, identifier: str, *, payload: Any = None, source: str = "manual", async_run: bool = True) -> dict[str, Any]:
        with self._lock:
            idx = self._find_idx_locked(identifier)
            if idx < 0:
                return {"success": False, "error": f"הטריגר לא נמצא: {identifier}"}
            trg = self._triggers[idx]
            tid = trg["id"]
            tname = trg.get("name", tid)
        if async_run:
            threading.Thread(
                target=self._execute_worker,
                args=(tid, payload, source),
                daemon=True,
                name=f"trg-run-{tid}",
            ).start()
            return {"success": True, "queued": True, "trigger_id": tid, "trigger_name": tname}
        return self._execute_worker(tid, payload, source)

    def fire_webhook(self, trigger_id: str, token: str | None, payload: Any = None) -> tuple[int, dict[str, Any]]:
        with self._lock:
            idx = self._find_idx_locked(trigger_id)
            if idx < 0:
                return 404, {"success": False, "error": "Webhook trigger not found"}
            trg = self._triggers[idx]
            if not trg.get("enabled", True):
                return 409, {"success": False, "error": "Trigger is disabled"}
            expected = str((trg.get("webhook") or {}).get("secret") or "")
            supplied = str(token or "").strip()
            if not expected or not supplied or not hmac.compare_digest(expected, supplied):
                return 401, {"success": False, "error": "Invalid webhook token"}
            tid = trg["id"]
            tname = trg.get("name", tid)

        threading.Thread(
            target=self._execute_worker,
            args=(tid, payload, "webhook"),
            daemon=True,
            name=f"trg-wh-{tid}",
        ).start()
        return 200, {"success": True, "accepted": True, "trigger_id": tid, "trigger_name": tname}

    def _scheduler_loop(self) -> None:
        while not self._stop_ev.is_set():
            try:
                self._tick()
            except Exception:
                pass
            self._stop_ev.wait(timeout=1.0)

    def _tick(self) -> None:
        exec_state = str(self._exec_state_fn() or "running").lower()
        if exec_state != "running":
            return

        now = time.time()
        due_ids: list[str] = []
        changed = False
        with self._lock:
            for trg in self._triggers:
                if not trg.get("enabled", True):
                    continue
                if _normalize_trigger_type(trg.get("trigger_type")) == "webhook":
                    continue
                nxt = trg.get("next_run_at")
                if nxt is None or now < float(nxt):
                    continue
                ttype = _normalize_trigger_type(trg.get("trigger_type"))
                if ttype == "one_shot" and (now - float(nxt)) > 300.0:
                    trg["enabled"] = False
                    trg["next_run_at"] = None
                    trg["last_status"] = "error"
                    trg["last_error"] = "פג תוקף תזמון חד-פעמי כשהשרת היה כבוי"
                    changed = True
                    continue

                if trg["id"] in self._active_runs:
                    continue

                if ttype == "one_shot":
                    trg["enabled"] = False
                    trg["next_run_at"] = None
                else:
                    trg["next_run_at"] = compute_next_run_ts(trg, now=now, after_run=True)
                changed = True
                due_ids.append(trg["id"])

            if changed:
                self._save()

        for tid in due_ids:
            threading.Thread(
                target=self._execute_worker,
                args=(tid, None, "schedule"),
                daemon=True,
                name=f"trg-sched-{tid}",
            ).start()
