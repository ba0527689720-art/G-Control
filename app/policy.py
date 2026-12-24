# -*- coding: utf-8 -*-
"""Safety policy & ToolConfirmation pattern based on Google ADK & Antigravity SDK."""

from __future__ import annotations

import enum
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class Decision(str, enum.Enum):
    APPROVE = "APPROVE"
    DENY = "DENY"
    ASK_USER = "ASK_USER"


class SafetyMode(str, enum.Enum):
    FULL_ACCESS = "full_access"
    SAFE = "safe"


class ToolConfirmation(BaseModel):
    """Mirrors google.adk.tools.tool_confirmation.ToolConfirmation."""

    model_config = ConfigDict(populate_by_name=True)

    confirmation_id: str = Field(default_factory=lambda: f"conf_{uuid.uuid4().hex[:11]}")
    tool_name: str = ""
    kind: str = "safe_mode"
    title_he: str | None = None
    hint: str = ""
    confirmed: bool = False
    rejected: bool = False
    payload: dict[str, Any] | None = None
    created_at_utc: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


READ_ONLY_TOOLS = {
    "ReadFile",
    "read_file",
    "list_dir",
    "list_directory",
    "find_files",
    "grep_search",
    "list_backups",
    "list_apps",
    "list_windows",
    "get_window_state",
    "get_desktop_state",
    "get_browser_state",
    "get_screen_size",
    "get_cursor_position",
    "zoom",
    "verify_state",
    "clipboard_read",
    "check_permissions",
    "get_config",
    "get_session",
    "list_sessions",
    "manage_task",
    "get_policy",
    "health_check",
    "health_report",
    "list_tools",
    "get_guide",
    "get_agent_cursor_state",
    "get_recording_state",
    "parse_visual_regions",
    "debug_window_info",
    "screenshot",
    "inspect_ui",
    "wait",
    "page",
    "move_cursor",
    "set_agent_cursor_enabled",
    "set_agent_cursor_motion",
    "set_agent_cursor_theme",
    "set_agent_cursor_badge",
    "stop_recording",
    "list_triggers",
    "list_accounts",
    "account_chat_state",
    "get_safety_settings",
    "get_system_info",
    "confirm_action",
    "check_for_update",
    "start_session",
    "end_session",
    "summary",
    "task_summary",
    "ask_user",
}

MUTATING_ENV_TOOLS = {
    "EditFile",
    "WriteFile",
    "Execute",
    "edit_file",
    "write_file",
    "multi_replace",
    "undo_file_edit",
    "execute",
    "exec",
    "exec_async",
    "agent_run",
}

SAFE_CONFIRM_TOOLS = MUTATING_ENV_TOOLS | {
    "computer", "browser", "recording",
    "click", "double_click", "right_click", "drag", "type_text",
    "set_value", "press_key", "hotkey", "launch_app", "kill_app", "invoke_menu",
    "run_steps", "run_script", "clipboard_write", "set_window_frame", "scroll",
    "open_app", "close_app", "type", "click_point", "drag_point", "move_point",
    "bring_to_front", "point", "start_recording",
    "install_extension", "set_config", "set_policy",
    "create_account", "update_account", "delete_account", "switch_account",
    "open_account_login", "account_chat_send", "account_chat_navigate", "account_chat_eval",
    "create_trigger", "update_trigger", "delete_trigger", "toggle_trigger", "run_trigger",
}


def detect_focus_steal(
    tool_name: str,
    args: dict[str, Any],
    *,
    agent_background_launch: bool = False,
) -> tuple[bool, str]:
    """Detect whether an action may steal window focus or move input to foreground."""
    act = (tool_name or "").strip()
    params = args if isinstance(args, dict) else {}
    dm = str(params.get("delivery_mode") or "").strip().lower()
    if dm == "foreground":
        return True, f"הפעולה {act} מבקשת מצב חזית (delivery_mode=foreground)"
    if bool(params.get("foreground_fallback")):
        return True, f"הפעולה {act} מאפשרת מעבר אוטומטי לחזית (foreground_fallback)"

    if act == "bring_to_front":
        return True, "הבאת חלון לקדמה (bring_to_front)"
    # In cua-driver v0.84.0+, only launch_app with start_minimized=True attempts silent background launch
    # (and fails closed with background_unavailable if Windows denies the foreground lock).
    # When agent_background_launch=True, our documented Win32 Agent Background Window Guard keeps
    # agent-launched windows at HWND_BOTTOM behind the user window without stealing focus.
    if act in ("launch_app", "open_app"):
        if agent_background_launch:
            return False, ""
        if not bool(params.get("start_minimized")):
            target = params.get("name") or params.get("path") or params.get("target") or params.get("app") or "יישום"
            return True, f"הפעלת יישום בחלון גלוי על המסך ({target})"
        return False, ""
    if act == "apps":
        launch_name = str(params.get("launch") or "").strip()
        if launch_name and not agent_background_launch:
            return True, f"הפעלת יישום בחלון גלוי על המסך ({launch_name})"
        return False, ""
    if act == "invoke_menu":
        return False, ""
    if act == "computer":
        actions = params.get("actions")
        if isinstance(actions, list):
            for step in actions:
                if isinstance(step, dict):
                    if str(step.get("delivery_mode") or "").strip().lower() == "foreground" or bool(step.get("foreground_fallback")):
                        return True, "אצוות computer כוללת שלב במצב חזית"
        return False, ""
    if act == "run_steps":
        steps = params.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, dict):
                    sub_args = step.get("args") if isinstance(step.get("args"), dict) else step
                    if str(sub_args.get("delivery_mode") or "").strip().lower() == "foreground" or bool(sub_args.get("foreground_fallback")):
                        return True, "אצוות run_steps כוללת שלב במצב חזית"
        return False, ""
    if act in ("point", "click_point", "move_point", "drag_point", "drag_and_drop"):
        if dm != "background":
            return True, f"פעולת עכבר גלובלית במסך ({act})"
        return False, ""
    if act in ("click", "double_click", "right_click", "scroll", "drag", "press_key", "hotkey", "type_text", "type"):
        tgt = params.get("target") if isinstance(params.get("target"), dict) else None
        is_desktop_target = bool(tgt and str(tgt.get("kind") or "").strip().lower() == "desktop")
        has_window_scope = bool(
            (tgt and (tgt.get("pid") is not None or tgt.get("window_id") is not None))
            or params.get("pid") is not None
            or params.get("window_id") is not None
            or params.get("element_token")
        )
        if (is_desktop_target or not has_window_scope) and dm != "background":
            return True, f"קלט ברמת שולחן העבודה ({act}) שעלול לגנוב פוקוס"
    return False, ""


def _is_packed_tool_read_only(tool_name: str, args: dict[str, Any]) -> bool:
    """Determine whether a v0.82+ packed tool invocation is strictly read-only."""
    if tool_name == "apps":
        return not bool(str(args.get("launch") or "").strip())
    if tool_name == "computer":
        actions = args.get("actions")
        return not (isinstance(actions, list) and len(actions) > 0)
    if tool_name == "browser":
        sub = str(args.get("action") or "").strip()
        return sub in ("", "get_browser_state", "page")
    if tool_name == "recording":
        sub = str(args.get("action") or "").strip()
        return sub in ("", "get_recording_state", "stop_recording")
    return False


class PolicyEngine:
    """Evaluates APPROVE / DENY / ASK_USER for tool invocations and manages pending confirmations."""

    def __init__(
        self,
        initial_mode: str = "full_access",
        *,
        allowed_tools: list[str] | None = None,
        disabled_tools: list[str] | None = None,
        confirm_tools: list[str] | None = None,
    ):
        self._lock = threading.Lock()
        self._mode = SafetyMode.SAFE if initial_mode == "safe" else SafetyMode.FULL_ACCESS
        self._disabled_tools: set[str] = set(disabled_tools or [])
        self._confirm_tools: set[str] = set(confirm_tools or []) - self._disabled_tools
        self._allowed_tools: set[str] = set(allowed_tools or []) - self._disabled_tools - self._confirm_tools
        self._pending: dict[str, ToolConfirmation] = {}
        self._events: dict[str, threading.Event] = {}

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode.value

    def set_mode(self, mode: str) -> str:
        normalized = mode.strip().lower()
        if normalized in ("safe", "safe_mode", "supervised"):
            new_mode = SafetyMode.SAFE
        elif normalized in ("full_access", "full", "autonomous"):
            new_mode = SafetyMode.FULL_ACCESS
        else:
            raise ValueError(f"Unsupported safety mode: {mode}. Use 'full_access' or 'safe'.")
        with self._lock:
            self._mode = new_mode
            return self._mode.value

    def set_tool_rules(
        self,
        *,
        allowed_tools: list[str] | None = None,
        disabled_tools: list[str] | None = None,
        confirm_tools: list[str] | None = None,
    ) -> dict[str, list[str]]:
        with self._lock:
            if disabled_tools is not None:
                self._disabled_tools = set(str(t) for t in disabled_tools if t)
            if confirm_tools is not None:
                self._confirm_tools = set(str(t) for t in confirm_tools if t) - self._disabled_tools
            if allowed_tools is not None:
                self._allowed_tools = set(str(t) for t in allowed_tools if t) - self._disabled_tools - self._confirm_tools
            else:
                self._allowed_tools -= (self._disabled_tools | self._confirm_tools)
            return {
                "allowed_tools": sorted(self._allowed_tools),
                "disabled_tools": sorted(self._disabled_tools),
                "confirm_tools": sorted(self._confirm_tools),
            }

    def get_tool_rules(self) -> dict[str, list[str]]:
        with self._lock:
            return {
                "allowed_tools": sorted(self._allowed_tools),
                "disabled_tools": sorted(self._disabled_tools),
                "confirm_tools": sorted(self._confirm_tools),
            }

    @staticmethod
    def is_safe_default_ask(tool_name: str) -> bool:
        if tool_name in READ_ONLY_TOOLS:
            return False
        return tool_name in SAFE_CONFIRM_TOOLS or tool_name.startswith("browser_")

    def get_tool_permission(self, tool_name: str) -> str:
        with self._lock:
            if tool_name in self._disabled_tools:
                return "disabled"
            if tool_name in self._confirm_tools:
                return "ask"
            if tool_name in self._allowed_tools:
                return "allowed"
            if self.is_safe_default_ask(tool_name):
                return "ask"
            return "allowed"

    def evaluate(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        confirmation_id: str | None = None,
        explicit_confirmed: bool = False,
    ) -> tuple[Decision, ToolConfirmation | None]:
        """Evaluate whether a tool call may run immediately or requires confirmation."""
        with self._lock:
            is_disabled = tool_name in self._disabled_tools
            requires_tool_confirm = tool_name in self._confirm_tools
            is_explicit_allowed = tool_name in self._allowed_tools
            mode = self._mode

        if mode == SafetyMode.FULL_ACCESS:
            return Decision.APPROVE, None

        if is_disabled:
            return Decision.DENY, None

        if confirmation_id:
            with self._lock:
                conf = self._pending.get(confirmation_id)
                if conf and conf.confirmed and not conf.rejected and conf.tool_name == tool_name:
                    return Decision.APPROVE, conf
                if conf and conf.rejected:
                    return Decision.DENY, conf

        if explicit_confirmed:
            return Decision.APPROVE, None

        if requires_tool_confirm:
            hint = self._build_hint(tool_name, args, custom=True)
            conf = self.create_pending_confirmation(
                tool_name,
                hint=hint,
                kind="safe_mode",
                title_he="נדרש אישור פעולה במצב בטוח",
                payload={"tool": tool_name, "args": args},
            )
            return Decision.ASK_USER, conf

        if is_explicit_allowed:
            return Decision.APPROVE, None

        if tool_name in READ_ONLY_TOOLS or _is_packed_tool_read_only(tool_name, args):
            return Decision.APPROVE, None

        if tool_name == "apps" or self.is_safe_default_ask(tool_name):
            hint = self._build_hint(tool_name, args)
            conf = self.create_pending_confirmation(
                tool_name,
                hint=hint,
                kind="safe_mode",
                title_he="נדרש אישור פעולה במצב בטוח",
                payload={"tool": tool_name, "args": args},
            )
            return Decision.ASK_USER, conf

        return Decision.APPROVE, None

    @staticmethod
    def _build_hint(tool_name: str, args: dict[str, Any], *, custom: bool = False) -> str:
        prefix = "נדרש אישור לכלי" if custom else "מצב בטוח"
        if tool_name in ("EditFile", "edit_file", "WriteFile", "write_file", "multi_replace"):
            return f"{prefix}: אישור משתמש לפני שינוי הקובץ '{args.get('path', '')}' ({tool_name})."
        if tool_name in ("Execute", "execute", "exec", "exec_async"):
            return f"{prefix}: אישור משתמש לפני הרצת פקודה: {str(args.get('command', ''))[:160]}"
        if tool_name == "apps" and args.get("launch"):
            return f"{prefix}: אישור משתמש לפני הפעלת אפליקציה '{args.get('launch')}'."
        if tool_name == "computer" and isinstance(args.get("actions"), list):
            return f"{prefix}: אישור משתמש לפני ביצוע {len(args.get('actions', []))} פעולות בחלון הפעיל."
        if tool_name in ("browser", "recording") and args.get("action"):
            return f"{prefix}: אישור משתמש לפני הפעלת {tool_name}.{args.get('action')}."
        return f"{prefix}: נדרש אישור משתמש להפעלת '{tool_name}'."

    def create_pending_confirmation(
        self,
        tool_name: str,
        *,
        hint: str = "",
        kind: str = "safe_mode",
        title_he: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> ToolConfirmation:
        conf = ToolConfirmation(
            tool_name=str(tool_name or ""),
            kind=str(kind or "safe_mode"),
            title_he=title_he,
            hint=str(hint or ""),
            confirmed=False,
            rejected=False,
            payload=payload,
        )
        with self._lock:
            self._pending[conf.confirmation_id] = conf
            self._events[conf.confirmation_id] = threading.Event()
        return conf

    def wait_for_confirmation(
        self,
        confirmation_id: str,
        *,
        timeout_s: float = 45.0,
        stop_check: Any = None,
    ) -> bool | None:
        with self._lock:
            conf = self._pending.get(confirmation_id)
            ev = self._events.get(confirmation_id)
            if conf and conf.confirmed:
                return True
            if conf and conf.rejected:
                return False
            if ev is None:
                ev = threading.Event()
                self._events[confirmation_id] = ev
        deadline = time.time() + max(1.0, float(timeout_s or 45.0))
        while True:
            if ev.wait(timeout=0.25):
                with self._lock:
                    c2 = self._pending.get(confirmation_id)
                    if c2 and c2.confirmed:
                        return True
                    return False
            if callable(stop_check):
                try:
                    if stop_check():
                        return False
                except Exception:
                    pass
            if time.time() >= deadline:
                return None

    def resolve_confirmation(self, confirmation_id: str, *, confirmed: bool) -> dict[str, Any]:
        with self._lock:
            conf = self._pending.get(confirmation_id)
            if not conf:
                return {"status": "error", "error": f"Confirmation ID not found: {confirmation_id}"}
            conf.confirmed = bool(confirmed)
            conf.rejected = not bool(confirmed)
            ev = self._events.get(confirmation_id)
            if ev is not None:
                ev.set()
            return {"status": "ok", "confirmation": conf.model_dump()}

    def list_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                c.model_dump()
                for c in self._pending.values()
                if not c.confirmed and not c.rejected
            ]
