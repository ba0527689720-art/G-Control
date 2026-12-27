# -*- coding: utf-8 -*-
"""Cross-Platform Local Control Server (Windows + macOS Bridge, Policy Gateway & Native UI API).

Preserves full compatibility with Chrome extension & relay endpoints
(/health, /status, /pair_request, /commands, /hint, /policy, /confirm, /screenshot, /action)
backed by cua-driver (MIT) and Google ADK EnvironmentToolset, plus Desktop UI routes (/ui/*).
"""

from __future__ import annotations

import argparse
import base64
import json
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any

from .accounts import AccountPoolManager
from .backup_hook import BackupHook
from .chat_bridge import StudioChatBridge
from .cloud_relay import CloudRelayManager, normalize_server_url
from .config import APP_VERSION, ServerConfig, configure_system_ssl, get_app_base_dir, load_config, resolve_app_asset, save_config, set_windows_autostart
from .container_sync import ContainerSyncMonitor
from .updater import UpdateManager

configure_system_ssl()
from .cua_adapter import CUA_TOOLS, CuaDriverAdapter
from .env_tools import LocalEnvironmentToolset
from .interactions_agent import InteractionsAgentLoop
from .policy import Decision, MUTATING_ENV_TOOLS, READ_ONLY_TOOLS, PolicyEngine, detect_focus_steal
from .triggers import TriggerManager


def _setup_win32_clipboard_ctypes():
    import ctypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_bool
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool
    return ctypes, user32, kernel32


def _read_clipboard_text(runtime: Any) -> str:
    if sys.platform == "win32":
        try:
            ctypes, user32, kernel32 = _setup_win32_clipboard_ctypes()
            if user32.OpenClipboard(None):
                try:
                    handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
                    if handle:
                        ptr = kernel32.GlobalLock(handle)
                        if ptr:
                            try:
                                return ctypes.wstring_at(ptr) or ""
                            finally:
                                kernel32.GlobalUnlock(handle)
                    return ""
                finally:
                    user32.CloseClipboard()
        except Exception:
            pass
    try:
        res = runtime.cua.call_tool("clipboard_read", {})
        sc = res.get("structuredContent") if isinstance(res.get("structuredContent"), dict) else {}
        val = sc.get("text")
        if isinstance(val, str):
            return val
    except Exception:
        pass
    return ""


def _write_clipboard_text(runtime: Any, text: str) -> bool:
    s = str(text or "")
    if sys.platform == "win32":
        try:
            ctypes, user32, kernel32 = _setup_win32_clipboard_ctypes()
            data = s.encode("utf-16-le") + b"\x00\x00"
            if user32.OpenClipboard(None):
                try:
                    user32.EmptyClipboard()
                    h_mem = kernel32.GlobalAlloc(0x0042, len(data))
                    if h_mem:
                        ptr = kernel32.GlobalLock(h_mem)
                        if ptr:
                            ctypes.memmove(ptr, data, len(data))
                            kernel32.GlobalUnlock(h_mem)
                            user32.SetClipboardData(13, h_mem)
                            return True
                finally:
                    user32.CloseClipboard()
        except Exception:
            pass
    try:
        res = runtime.cua.call_tool("clipboard_write", {"text": s})
        return bool(res.get("success"))
    except Exception:
        return False

TOOL_CATALOG: list[dict[str, Any]] = [
    # --- קבצים וטרמינל (ADK EnvironmentToolset) ---
    {"name": "ReadFile", "category": "קבצים וטרמינל", "description": "קריאת קובץ עם מספרי שורות וטווח שורות, או קובץ מדיה", "mutating": False},
    {"name": "read_file", "category": "קבצים וטרמינל", "description": "קריאת תוכן מלא של קובץ או קובץ תמונה/וידאו/שמע", "mutating": False},
    {"name": "EditFile", "category": "קבצים וטרמינל", "description": "עריכת מקטע מדויק בקובץ עם גיבוי אוטומטי לפני שינוי", "mutating": True},
    {"name": "edit_file", "category": "קבצים וטרמינל", "description": "עריכה כירורגית בקובץ קיים עם גיבוי אוטומטי", "mutating": True},
    {"name": "multi_replace", "category": "קבצים וטרמינל", "description": "החלפת מספר מקטעים לא-רציפים בקובץ בפעולה אחת", "mutating": True},
    {"name": "WriteFile", "category": "קבצים וטרמינל", "description": "יצירת קובץ חדש או כתיבה מלאה לקובץ עם גיבוי", "mutating": True},
    {"name": "write_file", "category": "קבצים וטרמינל", "description": "כתיבת תוכן מלא לקובץ (גיבוי נשמר אוטומטית)", "mutating": True},
    {"name": "list_dir", "category": "קבצים וטרמינל", "description": "הצגת רשימת הקבצים והתיקיות בנתיב מבוקש", "mutating": False},
    {"name": "list_directory", "category": "קבצים וטרמינל", "description": "סריקת תוכן תיקייה מקומית", "mutating": False},
    {"name": "find_files", "category": "קבצים וטרמינל", "description": "איתור קבצים לפי תבנית שם (Glob) במערכת הקבצים", "mutating": False},
    {"name": "grep_search", "category": "קבצים וטרמינל", "description": "חיפוש טקסט או ביטוי רגולרי בתוך קבצים", "mutating": False},
    {"name": "Execute", "category": "קבצים וטרמינל", "description": "הרצת פקודת טרמינל/מעטפת סינכרונית או ברקע", "mutating": True},
    {"name": "execute", "category": "קבצים וטרמינל", "description": "הפעלת פקודת מערכת (Shell) עם ניטור פלט", "mutating": True},
    {"name": "exec", "category": "קבצים וטרמינל", "description": "הרצת פקודת מעטפת מהירה", "mutating": True},
    {"name": "exec_async", "category": "קבצים וטרמינל", "description": "הרצת משימה ממושכת ברקע והחזרת מזהה תהליך", "mutating": True},
    {"name": "manage_task", "category": "קבצים וטרמינל", "description": "בדיקת סטטוס, יומנים, שליחת קלט או עצירה של משימת רקע", "mutating": False},
    {"name": "list_backups", "category": "קבצים וטרמינל", "description": "הצגת רשימת גיבויים אוטומטיים שנשמרו לפני עריכות", "mutating": False},
    {"name": "undo_file_edit", "category": "קבצים וטרמינל", "description": "שחזור קובץ לגרסה הקודמת מתוך הגיבוי האוטומטי", "mutating": True},

    # --- תצפית וחלונות ---
    {"name": "apps", "category": "תצפית וחלונות", "description": "רשימת אפליקציות עם חלונות גלויים, בחירה או הפעלה של אפליקציה (Packed v0.82+)", "mutating": False},
    {"name": "computer", "category": "שליטת מחשב", "description": "תצפית חיה (WGC) וביצוע עד 12 פעולות בחלון הנבחר עם view חד-פעמי (Packed v0.82+)", "mutating": True},
    {"name": "list_apps", "category": "תצפית וחלונות", "description": "רשימת אפליקציות מותקנות ורצות במערכת ההפעלה", "mutating": False},
    {"name": "list_windows", "category": "תצפית וחלונות", "description": "רשימת כל החלונות הפתוחים על המסך עם מיקום ומזהים", "mutating": False},
    {"name": "get_window_state", "category": "תצפית וחלונות", "description": "קריאת עץ הנגישות (UIA/AX) ואופציונלית צילום חלון", "mutating": False},
    {"name": "get_desktop_state", "category": "תצפית וחלונות", "description": "צילום שולחן העבודה המלא ומצב התצוגה", "mutating": False},
    {"name": "verify_state", "category": "תצפית וחלונות", "description": "אימות דטרמיניסטי של תנאים בחלון ספציפי", "mutating": False},
    {"name": "zoom", "category": "תצפית וחלונות", "description": "תקריב ברזולוציה מלאה על אזור מלבני בחלון", "mutating": False},
    {"name": "get_screen_size", "category": "תצפית וחלונות", "description": "קבלת רזולוציית המסך הראשית ומקדם קנה מידה", "mutating": False},
    {"name": "get_cursor_position", "category": "תצפית וחלונות", "description": "קבלת מיקום סמן העכבר הנוכחי על המסך", "mutating": False},
    {"name": "debug_window_info", "category": "תצפית וחלונות", "description": "מידע אבחוני מפורט על חלונות של תהליך", "mutating": False},
    {"name": "parse_visual_regions", "category": "תצפית וחלונות", "description": "זיהוי וניתוח אזורי טקסט ואייקונים מתוך לכידת מסך", "mutating": False},
    {"name": "screenshot", "category": "תצפית וחלונות", "description": "לכידת תמונת מסך של שולחן העבודה (תאימות גשר)", "mutating": False},
    {"name": "inspect_ui", "category": "תצפית וחלונות", "description": "סריקת ממשק משתמש של חלונות פתוחים (תאימות גשר)", "mutating": False},

    # --- שליטת מחשב (עכבר, מקלדת ואפליקציות) ---
    {"name": "click", "category": "שליטת מחשב", "description": "לחיצה שמאלית על אלמנט נגישות או קואורדינטות", "mutating": True},
    {"name": "double_click", "category": "שליטת מחשב", "description": "לחיצה כפולה על אלמנט או מיקום", "mutating": True},
    {"name": "right_click", "category": "שליטת מחשב", "description": "לחיצה ימנית לפתיחת תפריט הקשר", "mutating": True},
    {"name": "drag", "category": "שליטת מחשב", "description": "גרירת עכבר מנקודה לנקודה", "mutating": True},
    {"name": "scroll", "category": "שליטת מחשב", "description": "גלילה למעלה, למטה או לצדדים בחלון ממוקד", "mutating": True},
    {"name": "type_text", "category": "שליטת מחשב", "description": "הקלדת טקסט לחלון פעיל או ממוקד", "mutating": True},
    {"name": "set_value", "category": "שליטת מחשב", "description": "הזנת ערך ישיר לשדה קלט דרך ממשק הנגישות", "mutating": True},
    {"name": "press_key", "category": "שליטת מחשב", "description": "לחיצה על מקש בודד במקלדת", "mutating": True},
    {"name": "hotkey", "category": "שליטת מחשב", "description": "לחיצה על צירוף מקשים (כגון Ctrl+C / Cmd+C)", "mutating": True},
    {"name": "launch_app", "category": "שליטת מחשב", "description": "הפעלת תוכנה או יישום במחשב", "mutating": True},
    {"name": "kill_app", "category": "שליטת מחשב", "description": "סגירה כפויה של תהליך לפי מזהה PID", "mutating": True},
    {"name": "bring_to_front", "category": "שליטת מחשב", "description": "העלאת חלון של אפליקציה לחזית המסך", "mutating": True},
    {"name": "set_window_frame", "category": "שליטת מחשב", "description": "שינוי מיקום וגודל של חלון", "mutating": True},
    {"name": "invoke_menu", "category": "שליטת מחשב", "description": "בחירת פקודה מתוך תפריט מערכת של אפליקציה", "mutating": True},
    {"name": "clipboard_read", "category": "שליטת מחשב", "description": "קריאת טקסט או סוגי נתונים מלוח ההעתקה", "mutating": False},
    {"name": "clipboard_write", "category": "שליטת מחשב", "description": "כתיבת טקסט או תמונה ללוח ההעתקה של המערכת", "mutating": True},
    {"name": "run_steps", "category": "שליטת מחשב", "description": "הרצת רצף פעולות מחשב בקריאה מרוכזת אחת", "mutating": True},
    {"name": "run_script", "category": "שליטת מחשב", "description": "הרצת סקריפט אוטומציה פנימי בדרייבר", "mutating": True},
    {"name": "point", "category": "שליטת מחשב", "description": "לחיצה או ריחוף לפי קואורדינטות מנורמלות 0-1000", "mutating": True},
    {"name": "click_point", "category": "שליטת מחשב", "description": "לחיצה מנורמלת 0-1000 (תאימות גשר)", "mutating": True},
    {"name": "move_point", "category": "שליטת מחשב", "description": "הזזת סמן לקואורדינטה מנורמלת 0-1000", "mutating": True},
    {"name": "drag_point", "category": "שליטת מחשב", "description": "גרירה לפי קואורדינטות מנורמלות 0-1000", "mutating": True},
    {"name": "open_app", "category": "שליטת מחשב", "description": "פתיחת תוכנה לפי שם או נתיב (תאימות גשר)", "mutating": True},
    {"name": "close_app", "category": "שליטת מחשב", "description": "סגירת חלון או תוכנה לפי שם או PID", "mutating": True},
    {"name": "type", "category": "שליטת מחשב", "description": "הקלדת טקסט ואופציונלית Enter (תאימות גשר)", "mutating": True},
    {"name": "wait", "category": "שליטת מחשב", "description": "המתנה מבוקרת ורענון תצפית מסך", "mutating": False},

    # --- דפדפן וכרום (CDP) ---
    {"name": "browser", "category": "דפדפן וכרום", "description": "ממשק דפדפן מאוחד (Packed v0.82+) המריץ כלי CDP לפי שם פעולה", "mutating": True},
    {"name": "get_browser_state", "category": "דפדפן וכרום", "description": "קריאת מצב הדפדפן, כרטיסיות ומבנה הדף הפעיל", "mutating": False},
    {"name": "browser_prepare", "category": "דפדפן וכרום", "description": "חיבור כלי השליטה לכרום או דפדפן פעיל", "mutating": True},
    {"name": "browser_navigate", "category": "דפדפן וכרום", "description": "ניווט לכתובת URL בכרטיסיית דפדפן מקושרת", "mutating": True},
    {"name": "browser_motion_policy", "category": "דפדפן וכרום", "description": "החלת מדיניות הפחתת תנועה בדפדפן", "mutating": True},
    {"name": "browser_click", "category": "דפדפן וכרום", "description": "לחיצה על אלמנט DOM או נקודה בכרטיסיית דפדפן", "mutating": True},
    {"name": "browser_type", "category": "דפדפן וכרום", "description": "הזנת טקסט לשדה בדפדפן דרך CDP", "mutating": True},
    {"name": "browser_select", "category": "דפדפן וכרום", "description": "בחירת אפשרות מתוך תיבת select בדף אינטרנט", "mutating": True},
    {"name": "browser_dialog", "category": "דפדפן וכרום", "description": "טיפול בחלוניות alert / confirm / prompt בדפדפן", "mutating": True},
    {"name": "browser_set_input_files", "category": "דפדפן וכרום", "description": "שיוך קובץ מקומי ישירות לשדה העלאת קבצים בדף", "mutating": True},
    {"name": "browser_download", "category": "דפדפן וכרום", "description": "הורדת קובץ מהדפדפן לנתיב מאושר", "mutating": True},
    {"name": "browser_pointer", "category": "דפדפן וכרום", "description": "פעולות ריחוף, גלילה, גרירה או קליק ימני בדפדפן", "mutating": True},
    {"name": "page", "category": "דפדפן וכרום", "description": "קריאת טקסט או שאילתת DOM בדף (תאימות מדור קודם)", "mutating": False},

    # --- סמן והקלטה ---
    {"name": "move_cursor", "category": "סמן והקלטה", "description": "הזזת סמן הסוכן הוויזואלי על המסך", "mutating": False},
    {"name": "set_agent_cursor_enabled", "category": "סמן והקלטה", "description": "הצגה או הסתרה של סמן הסוכן לסשן", "mutating": False},
    {"name": "set_agent_cursor_motion", "category": "סמן והקלטה", "description": "הגדרת סגנון ומהירות התנועה של סמן הסוכן", "mutating": False},
    {"name": "get_agent_cursor_state", "category": "סמן והקלטה", "description": "קבלת מצב, מיקום ועיצוב סמן הסוכן", "mutating": False},
    {"name": "set_agent_cursor_theme", "category": "סמן והקלטה", "description": "בחירת ערכת נושא לסמן הסוכן", "mutating": False},
    {"name": "set_agent_cursor_badge", "category": "סמן והקלטה", "description": "הצגת תווית טקסט מתחת לסמן הסוכן", "mutating": False},
    {"name": "recording", "category": "סמן והקלטה", "description": "ממשק הקלטה מאוחד (Packed v0.82+) להפעלה, עצירה ובדיקת סטטוס", "mutating": True},
    {"name": "start_recording", "category": "סמן והקלטה", "description": "התחלת הקלטת מסלול פעולות הסוכן", "mutating": True},
    {"name": "stop_recording", "category": "סמן והקלטה", "description": "עצירת הקלטת פעולות ושמירת התוצר", "mutating": False},
    {"name": "get_recording_state", "category": "סמן והקלטה", "description": "בדיקת סטטוס מקליט הפעולות", "mutating": False},

    # --- סוכן והרשאות ---
    {"name": "agent_run", "category": "סוכן והרשאות", "description": "הפעלת לולאת סוכן חכמה דרך Gemini Interactions API", "mutating": True},
    {"name": "get_policy", "category": "סוכן והרשאות", "description": "קריאת מצב הבטיחות והבקשות הממתינות לאישור", "mutating": False},
    {"name": "set_policy", "category": "סוכן והרשאות", "description": "החלפת מצב הרשאות בין בטוח (Safe) לגישה מלאה", "mutating": False},
    {"name": "get_safety_settings", "category": "סוכן והרשאות", "description": "קבלת הגדרות מדיניות והרשאות שרת", "mutating": False},
    {"name": "confirm_action", "category": "סוכן והרשאות", "description": "אישור או דחייה של בקשת ToolConfirmation ממתינה", "mutating": False},
    {"name": "health_check", "category": "סוכן והרשאות", "description": "בדיקת בריאות מלאה של השרת, הדרייבר והטלמטריה", "mutating": False},
    {"name": "get_system_info", "category": "סוכן והרשאות", "description": "קבלת מידע מערכת, פורט ורזולוציה", "mutating": False},
    {"name": "list_tools", "category": "סוכן והרשאות", "description": "הצגת כל הכלים הזמינים לסוכן ומצב ההרשאה שלהם", "mutating": False},

    # --- מערכת והגדרות דרייבר ---
    {"name": "start_session", "category": "מערכת והגדרות דרייבר", "description": "יצירת סשן עבודה מנוהל בדרייבר", "mutating": False},
    {"name": "get_session", "category": "מערכת והגדרות דרייבר", "description": "קריאת פרטי מצב של סשן פעיל", "mutating": False},
    {"name": "list_sessions", "category": "מערכת והגדרות דרייבר", "description": "רשימת סשנים פעילים בדרייבר", "mutating": False},
    {"name": "end_session", "category": "מערכת והגדרות דרייבר", "description": "סיום סשן עבודה ושחרור משאבים", "mutating": False},
    {"name": "check_permissions", "category": "מערכת והגדרות דרייבר", "description": "בדיקת הרשאות מערכת ההפעלה (UIA / Accessibility / Screen Recording)", "mutating": False},
    {"name": "health_report", "category": "מערכת והגדרות דרייבר", "description": "דוח אבחון קצה-לקצה של הדרייבר", "mutating": False},
    {"name": "get_config", "category": "מערכת והגדרות דרייבר", "description": "קריאת הגדרות הדרייבר השמורות", "mutating": False},
    {"name": "set_config", "category": "מערכת והגדרות דרייבר", "description": "עדכון הגדרות הדרייבר בזמן אמת", "mutating": True},
    {"name": "get_guide", "category": "מערכת והגדרות דרייבר", "description": "קריאת מדריך השימוש המובנה של הדרייבר", "mutating": False},
    {"name": "check_for_update", "category": "מערכת והגדרות דרייבר", "description": "בדיקת עדכוני גרסה לדרייבר", "mutating": False},
    {"name": "install_extension", "category": "מערכת והגדרות דרייבר", "description": "התקנה או תצוגה מקדימה של הרחבות דרייבר אופציונליות", "mutating": True},

    # --- טריגרים ותזמונים ---
    {"name": "list_triggers", "category": "טריגרים ותזמונים", "description": "הצגת כל הטריגרים, התזמונים, ה-Webhooks והיסטוריית הריצות", "mutating": False},
    {"name": "create_trigger", "category": "טריגרים ותזמונים", "description": "יצירת טריגר מתוזמן או Webhook חדש עם בחירת שיחה קיימת או חדשה", "mutating": True},
    {"name": "update_trigger", "category": "טריגרים ותזמונים", "description": "עדכון הגדרות טריגר קיים", "mutating": True},
    {"name": "delete_trigger", "category": "טריגרים ותזמונים", "description": "מחיקת טריגר קיים", "mutating": True},
    {"name": "toggle_trigger", "category": "טריגרים ותזמונים", "description": "הפעלה או השהיה של טריגר קיים", "mutating": True},
    {"name": "run_trigger", "category": "טריגרים ותזמונים", "description": "הפעלה מיידית של טריגר ושליחת הפקודה לצ׳אט", "mutating": True},

    # --- חשבונות גוגל מרובים ודפדפן פנימי מקבילי ---
    {"name": "list_accounts", "category": "חשבונות ודפדפן פנימי", "description": "הצגת כל פרופילי החשבונות המבודדים וסטטוס הדפדפן הפנימי של כל אחד", "mutating": False},
    {"name": "create_account", "category": "חשבונות ודפדפן פנימי", "description": "יצירת פרופיל חשבון גוגל מבודד חדש עם הגדרות שרת ופרויקט נפרדות", "mutating": True},
    {"name": "update_account", "category": "חשבונות ודפדפן פנימי", "description": "עדכון הגדרות חשבון קיים (שם, מייל, קישור לפרויקט, כתובת שרת)", "mutating": True},
    {"name": "delete_account", "category": "חשבונות ודפדפן פנימי", "description": "מחיקת פרופיל חשבון משני ותיקיית הדפדפן שלו", "mutating": True},
    {"name": "switch_account", "category": "חשבונות ודפדפן פנימי", "description": "מעבר לחשבון פעיל עם החלפה אוטומטית של הצ׳אט, כתובת הפרויקט וכתובת השרת", "mutating": True},
    {"name": "open_account_login", "category": "חשבונות ודפדפן פנימי", "description": "פתיחת חלון הדפדפן הפנימי המבודד של חשבון ספציפי לצורך התחברות לגוגל", "mutating": True},
    {"name": "account_chat_state", "category": "חשבונות ודפדפן פנימי", "description": "קריאת מצב הצ׳אט, היסטוריה והודעות מחשבון אחר במקביל בלי להפריע לחשבון הפעיל", "mutating": False},
    {"name": "account_chat_send", "category": "חשבונות ודפדפן פנימי", "description": "שליחת הודעה או הפעלת שיחה בדפדפן הפנימי של חשבון מסוים במקביל", "mutating": True},
    {"name": "account_chat_navigate", "category": "חשבונות ודפדפן פנימי", "description": "ניווט דפדפן פנימי של חשבון ספציפי לכתובת URL במקביל בלי לגעת בחשבון הפעיל", "mutating": True},
    {"name": "account_chat_eval", "category": "חשבונות ודפדפן פנימי", "description": "הרצת סקריפט JavaScript בדף הפתוח בדפדפן הפנימי של חשבון ספציפי במקביל", "mutating": True},
]

PERMISSION_CATEGORIES: list[dict[str, Any]] = [
    {
        "id": "files_read",
        "title": "קריאה וחיפוש קבצים",
        "description": "סריקת תיקיות, חיפוש תוכן וקריאת קבצים, מדיה וגיבויים",
        "items": [
            {"id": "read_files", "title": "קריאת קבצים ומדיה", "description": "קריאת קבצי טקסט, קוד, תמונות, אודיו, וידאו ו-PDF", "tools": ["read_file", "ReadFile"], "safe_default": "allowed"},
            {"id": "scan_files", "title": "סריקת תיקיות וחיפוש", "description": "הצגת תיקיות, איתור קבצים וחיפוש טקסט בתוך קבצים", "tools": ["list_dir", "list_directory", "find_files", "grep_search"], "safe_default": "allowed"},
            {"id": "view_backups", "title": "צפייה ברשימת גיבויים", "description": "הצגת היסטוריית גיבויים אוטומטיים שנשמרו", "tools": ["list_backups"], "safe_default": "allowed"},
        ],
    },
    {
        "id": "files_write",
        "title": "עריכה וכתיבת קבצים (עם גיבוי אוטומטי)",
        "description": "שינוי, החלפה, יצירה ושחזור קבצים במחשב (גיבוי נשמר אוטומטית)",
        "items": [
            {"id": "edit_files", "title": "עריכת קבצים קיימים", "description": "עריכה כירורגית והחלפות מרובות בקבצים קיימים", "tools": ["edit_file", "EditFile", "multi_replace"], "safe_default": "ask"},
            {"id": "write_files", "title": "יצירה וכתיבה לקבצים", "description": "יצירת קבצים חדשים או כתיבה מלאה לקובץ", "tools": ["write_file", "WriteFile"], "safe_default": "ask"},
            {"id": "restore_files", "title": "שחזור קובץ מגיבוי", "description": "החזרת קובץ לגרסה הקודמת מתוך הגיבוי האוטומטי", "tools": ["undo_file_edit"], "safe_default": "ask"},
        ],
    },
    {
        "id": "system_exec",
        "title": "הרצת פקודות מערכת וטרמינל",
        "description": "הפעלת פקודות מעטפת, סקריפטים ותהליכי רקע במחשב",
        "items": [
            {"id": "exec_sync", "title": "הרצת פקודת טרמינל / מעטפת", "description": "הפעלת פקודות Shell, PowerShell ו-CLI", "tools": ["exec", "execute", "Execute"], "safe_default": "ask"},
            {"id": "exec_bg", "title": "הפעלת משימות ממושכות ברקע", "description": "הרצת שרתים או תהליכים ברקע", "tools": ["exec_async"], "safe_default": "ask"},
            {"id": "exec_manage", "title": "ניטור וניהול משימות רקע", "description": "צפייה בלוגים, סטטוס ועצירת תהליכי רקע", "tools": ["manage_task"], "safe_default": "allowed"},
        ],
    },
    {
        "id": "screen_observe",
        "title": "תצפית מסך וחלונות",
        "description": "צילום מסך, תקריב, רשימת תוכנות וקריאת מבנה חלונות (קריאה בלבד)",
        "items": [
            {"id": "obs_windows", "title": "רשימת חלונות ואפליקציות", "description": "זיהוי חלונות פתוחים ואפליקציות רצות", "tools": ["apps", "list_windows", "list_apps", "debug_window_info"], "safe_default": "allowed"},
            {"id": "obs_uia", "title": "קריאת ממשק הנגישות של חלון", "description": "קריאת כפתורים, שדות וטקסט מתוך חלונות", "tools": ["get_window_state", "inspect_ui", "verify_state"], "safe_default": "allowed"},
            {"id": "obs_capture", "title": "צילום מסך ותקריב", "description": "לכידת מסך וניתוח חזותי", "tools": ["get_desktop_state", "screenshot", "zoom", "parse_visual_regions"], "safe_default": "allowed"},
            {"id": "obs_screen_info", "title": "מידע מסך ומיקום סמן", "description": "רזולוציה, קנה מידה והמתנה מבוקרת", "tools": ["get_screen_size", "get_cursor_position", "wait"], "safe_default": "allowed"},
        ],
    },
    {
        "id": "pc_control",
        "title": "שליטה במחשב, מקלדת, עכבר ואפליקציות",
        "description": "לחיצות, הקלדה, קיצורי מקשים, פתיחת/סגירת תוכנות ולוח ההעתקה",
        "items": [
            {"id": "pc_mouse", "title": "לחיצות עכבר, גרירה וגלילה", "description": "פעולות עכבר ולחיצה על אלמנטים וקואורדינטות", "tools": ["click", "double_click", "right_click", "drag", "scroll", "point", "click_point", "move_point", "drag_point"], "safe_default": "ask"},
            {"id": "pc_keyboard", "title": "הקלדת טקסט וקיצורי מקשים", "description": "הזנת טקסט, מילוי שדות ולחיצות מקלדת", "tools": ["type_text", "set_value", "type", "press_key", "hotkey"], "safe_default": "ask"},
            {"id": "pc_apps", "title": "פתיחה, סגירה וניהול חלונות", "description": "הפעלה וסגירה של תוכנות והזזת חלונות", "tools": ["launch_app", "open_app", "kill_app", "close_app", "bring_to_front", "set_window_frame", "invoke_menu"], "safe_default": "ask"},
            {"id": "pc_clip_read", "title": "קריאה מלוח ההעתקה (Clipboard)", "description": "קריאת טקסט מועתק מהלוח", "tools": ["clipboard_read"], "safe_default": "allowed"},
            {"id": "pc_clip_write", "title": "כתיבה ללוח ההעתקה (Clipboard)", "description": "העתקת תוכן ללוח המערכת", "tools": ["clipboard_write"], "safe_default": "ask"},
            {"id": "pc_scripts", "title": "שליטה מואצת ורצפי פעולות", "description": "ממשק השליטה המאוחד (computer) וביצוע מקבץ פעולות וסקריפטים בקריאה אחת", "tools": ["computer", "run_steps", "run_script"], "safe_default": "ask"},
        ],
    },
    {
        "id": "browser_control",
        "title": "שליטה בדפדפן וכרום",
        "description": "קריאת דפים, ניווט, לחיצות, מילוי טפסים והורדות בדפדפן",
        "items": [
            {"id": "br_read", "title": "קריאת מצב הדף והכרטיסיות", "description": "קריאת מבנה הדף (DOM), טקסט וכרטיסיות פתוחות", "tools": ["get_browser_state", "page"], "safe_default": "allowed"},
            {"id": "br_nav", "title": "חיבור וניווט לכתובות URL", "description": "פתיחת דפים וחיבור לכרום או דפדפן פנימי", "tools": ["browser_prepare", "browser_navigate", "browser_motion_policy"], "safe_default": "ask"},
            {"id": "br_interact", "title": "לחיצות, הקלדה ובחירה בדף", "description": "לחיצה על כפתורים, מילוי טפסים, גלילה וממשק הדפדפן המאוחד", "tools": ["browser", "browser_click", "browser_type", "browser_select", "browser_pointer"], "safe_default": "ask"},
            {"id": "br_files_dlg", "title": "העלאות, הורדות וחלוניות דפדפן", "description": "שליחת קבצים לטפסים, הורדות ואישור התראות דפדפן", "tools": ["browser_set_input_files", "browser_download", "browser_dialog"], "safe_default": "ask"},
        ],
    },
    {
        "id": "accounts_triggers",
        "title": "חשבונות, טריגרים, הקלטה והגדרות מערכת",
        "description": "ניהול חשבונות ודפדפן פנימי, טריגרים מתוזמנים, סמן והקלטות, והגדרות דרייבר",
        "items": [
            {"id": "acc_read", "title": "צפייה בחשבונות, טריגרים ואבחון", "description": "קריאת מידע על חשבונות, טריגרים ובריאות המערכת", "tools": ["list_accounts", "account_chat_state", "list_triggers", "list_tools", "get_policy", "get_safety_settings", "health_check", "get_system_info", "check_permissions", "health_report", "get_config", "get_guide", "get_session", "list_sessions", "start_session", "end_session", "confirm_action", "check_for_update"], "safe_default": "allowed"},
            {"id": "acc_switch", "title": "מעבר חשבון ושליטה בצ׳אט חשבון", "description": "מעבר בין פרופילים והפעלת פעולות בדפדפן של חשבון ספציפי", "tools": ["switch_account", "open_account_login", "account_chat_send", "account_chat_navigate", "account_chat_eval"], "safe_default": "ask"},
            {"id": "acc_manage", "title": "יצירה, עריכה ומחיקת חשבונות וטריגרים", "description": "שינוי הגדרות חשבונות והקמת/הרצת טריגרים", "tools": ["create_account", "update_account", "delete_account", "create_trigger", "update_trigger", "delete_trigger", "toggle_trigger", "run_trigger"], "safe_default": "ask"},
            {"id": "rec_cursor", "title": "סמן חזותי והקלטת פעולות (קריאה/מצב)", "description": "תצוגת סמן הסוכן וסטטוס הקלטה", "tools": ["move_cursor", "set_agent_cursor_enabled", "set_agent_cursor_motion", "get_agent_cursor_state", "set_agent_cursor_theme", "set_agent_cursor_badge", "stop_recording", "get_recording_state"], "safe_default": "allowed"},
            {"id": "rec_run", "title": "הקלטת מסך ומסלול פעולות", "description": "הקלטת פעולות ומסך דרך הדרייבר", "tools": ["recording", "start_recording"], "safe_default": "ask"},
            {"id": "sys_admin", "title": "הרצת סוכן אוטונומי והגדרות דרייבר", "description": "הפעלת סוכן, שינוי מדיניות ותוספי דרייבר", "tools": ["agent_run", "set_policy", "set_config", "install_extension"], "safe_default": "ask"},
        ],
    },
]

TRIGGER_READ_ONLY_ACTIONS = {"list_triggers"}

DIAGNOSTIC_PASSTHROUGH_ACTIONS = {
    "command_ack",
    "get_policy",
    "set_policy",
    "safety_settings",
    "get_safety_settings",
    "confirm_action",
    "health_check",
    "get_system_info",
    "list_tools",
    "list_backups",
    "get_config",
    "check_permissions",
    "list_triggers",
    "list_accounts",
    "account_chat_state",
}


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class TokenVault:
    """Loads/saves gctrl_* tokens and stays compatible with legacy GeminiControl tokens."""

    def __init__(self, tokens_file: Path, legacy_tokens_file: Path):
        self.tokens_file = tokens_file
        self.legacy_tokens_file = legacy_tokens_file
        self._lock = threading.Lock()
        self._tokens: set[str] = set()
        self._load()

    def _load(self) -> None:
        for path in (self.tokens_file, self.legacy_tokens_file):
            if path.exists():
                try:
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                    if isinstance(data, list):
                        self._tokens.update(str(t) for t in data if t)
                    elif isinstance(data, dict):
                        for item in data.get("tokens", []):
                            if item:
                                self._tokens.add(str(item))
                        if data.get("token"):
                            self._tokens.add(str(data["token"]))
                except Exception:
                    pass

    def is_valid(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            return token in self._tokens

    def issue_token(self) -> str:
        tok = "gctrl_" + secrets.token_hex(24)
        with self._lock:
            self._tokens.add(tok)
            self.tokens_file.write_text(
                json.dumps({"tokens": sorted(self._tokens)}, indent=2),
                encoding="utf-8",
            )
        return tok


ACTION_LABELS_HE: dict[str, str] = {
    # קבצים, גיבויים וטרמינל
    "ReadFile": "קריאת קובץ",
    "read_file": "קריאת קובץ",
    "EditFile": "עריכת קובץ",
    "edit_file": "עריכת קובץ",
    "multi_replace": "עריכה מרובה בקובץ",
    "WriteFile": "כתיבת קובץ",
    "write_file": "כתיבת קובץ",
    "list_dir": "סריקת תיקייה",
    "list_directory": "סריקת תיקייה",
    "find_files": "חיפוש קבצים",
    "grep_search": "חיפוש טקסט בקבצים",
    "Execute": "הרצת פקודה בטרמינל",
    "execute": "הרצת פקודה בטרמינל",
    "exec": "הרצת פקודה בטרמינל",
    "exec_async": "הרצת משימה ברקע",
    "manage_task": "ניהול משימת רקע",
    "list_backups": "בדיקת גיבויים",
    "undo_file_edit": "שחזור קובץ מגיבוי",
    # תצפית מסך וחלונות
    "list_apps": "סריקת אפליקציות",
    "list_windows": "סריקת חלונות פתוחים",
    "get_window_state": "סריקה וצילום חלון",
    "get_desktop_state": "צילום מסך מלא",
    "screenshot": "צילום מסך",
    "zoom": "צילום תקריב במסך",
    "crop": "צילום תקריב במסך",
    "verify_state": "אימות מצב חלון",
    "get_screen_size": "בדיקת רזולוציית מסך",
    "get_cursor_position": "בדיקת מיקום סמן",
    "debug_window_info": "בדיקת פרטי חלון",
    "parse_visual_regions": "ניתוח חזותי של מסך",
    "inspect_ui": "סריקת ממשק חלון",
    # שליטה במחשב (עכבר, מקלדת, אפליקציות ולוח העתקה)
    "click": "לחיצה בעכבר",
    "double_click": "לחיצה כפולה",
    "right_click": "קליק ימני",
    "point": "לחיצה לפי מיקום",
    "click_point": "לחיצה לפי מיקום",
    "move_cursor": "הזזת סמן העכבר",
    "move_point": "הזזת סמן העכבר",
    "drag": "גרירה בעכבר",
    "drag_point": "גרירה בעכבר",
    "drag_and_drop": "גרירה בעכבר",
    "scroll": "גלילה במסך",
    "type_text": "הקלדת טקסט",
    "type": "הקלדת טקסט",
    "set_value": "הזנת ערך לשדה",
    "press_key": "לחיצה על מקש",
    "hotkey": "לחיצה על קיצור מקשים",
    "launch_app": "פתיחת תוכנה",
    "open_app": "פתיחת תוכנה",
    "kill_app": "סגירת תוכנה",
    "close_app": "סגירת תוכנה",
    "bring_to_front": "הבאת חלון לקדמה",
    "set_window_frame": "שינוי גודל/מיקום חלון",
    "invoke_menu": "בחירה מתפריט אפליקציה",
    "clipboard_read": "קריאה מלוח ההעתקה",
    "clipboard_write": "העתקה ללוח המערכת",
    "run_steps": "הרצת רצף פעולות",
    "run_script": "הרצת סקריפט אוטומציה",
    "wait": "המתנה וצילום מסך",
    # דפדפן וכרום (CDP)
    "get_browser_state": "קריאת מצב הדפדפן",
    "browser_prepare": "חיבור לכלי שליטה בדפדפן",
    "browser_navigate": "ניווט לכתובת בדפדפן",
    "browser_motion_policy": "הגדרת תנועה בדפדפן",
    "browser_click": "לחיצה בדף אינטרנט",
    "browser_type": "הקלדה בדף אינטרנט",
    "browser_select": "בחירה מתפריט בדף",
    "browser_dialog": "טיפול בחלונית דפדפן",
    "browser_set_input_files": "העלאת קובץ בדפדפן",
    "browser_download": "הורדת קובץ מהדפדפן",
    "browser_pointer": "פעולת עכבר בדף אינטרנט",
    "page": "קריאת תוכן דף",
    # סמן והקלטות
    "set_agent_cursor_enabled": "הצגת/הסתרת סמן סוכן",
    "set_agent_cursor_motion": "הגדרת תנועת סמן סוכן",
    "get_agent_cursor_state": "בדיקת מצב סמן סוכן",
    "set_agent_cursor_theme": "שינוי עיצוב סמן סוכן",
    "set_agent_cursor_badge": "עדכון תווית סמן סוכן",
    "start_recording": "התחלת הקלטת מסך",
    "stop_recording": "עצירת הקלטת מסך",
    "get_recording_state": "בדיקת סטטוס הקלטה",
    # חשבונות וצ׳אט מקבילי
    "list_accounts": "בדיקת רשימת חשבונות",
    "create_account": "יצירת חשבון חדש",
    "update_account": "עדכון הגדרות חשבון",
    "delete_account": "מחיקת חשבון",
    "switch_account": "החלפת חשבון פעיל",
    "open_account_login": "פתיחת דפדפן להתחברות חשבון",
    "account_chat_state": "בדיקת מצב צ׳אט חשבון",
    "account_chat_send": "שליחת הודעה בחשבון",
    "account_chat_navigate": "ניווט בדפדפן חשבון",
    "account_chat_eval": "הרצת סקריפט בדפדפן חשבון",
    # טריגרים ותזמונים
    "list_triggers": "בדיקת רשימת טריגרים",
    "create_trigger": "יצירת טריגר אוטומטי",
    "update_trigger": "עדכון טריגר",
    "delete_trigger": "מחיקת טריגר",
    "toggle_trigger": "הפעלת/השהיית טריגר",
    "run_trigger": "הרצת טריגר",
    "reset_trigger_chat": "איפוס שיחה של טריגר",
    "fire_webhook_trigger": "הפעלת טריגר Webhook",
    # סוכן, מדיניות, דרייבר ואינטראקציה
    "agent_run": "הרצת סוכן אוטונומי",
    "get_policy": "בדיקת מדיניות והרשאות",
    "set_policy": "עדכון מצב הרשאות",
    "safety_settings": "בדיקת הגדרות בטיחות",
    "get_safety_settings": "בדיקת הגדרות בטיחות",
    "confirm_action": "אישור/דחיית פעולה",
    "health_check": "בדיקת תקינות המערכת",
    "health_report": "דוח אבחון מערכת",
    "get_system_info": "קבלת פרטי מערכת",
    "list_tools": "בדיקת רשימת כלים",
    "start_session": "פתיחת סשן עבודה",
    "get_session": "בדיקת סשן עבודה",
    "list_sessions": "בדיקת סשנים פעילים",
    "end_session": "סיום סשן עבודה",
    "check_permissions": "בדיקת הרשאות מערכת",
    "get_config": "קריאת הגדרות דרייבר",
    "set_config": "עדכון הגדרות דרייבר",
    "get_guide": "קריאת מדריך מערכת",
    "check_for_update": "בדיקת עדכוני דרייבר",
    "install_extension": "התקנת הרחבת דרייבר",
    "ask_user": "שאלה למשתמש",
    "ask": "שאלה למשתמש",
    "summary": "הצגת סיכום למשתמש",
    "command_ack": "אישור פקודה",
    "apps": "ניהול אפליקציות",
    "computer": "שליטה בחלון/מחשב",
    "browser": "שליטה בדפדפן",
    "recording": "הקלטת פעולות",
}

_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".ogg", ".pdf"}


def _action_label_he(act: str, params: dict[str, Any] | None = None) -> str:
    p = params if isinstance(params, dict) else {}
    if act == "get_window_state":
        if p.get("include_accessibility_tree") is False:
            return "צילום מסך של חלון"
        if p.get("include_screenshot") is False:
            return "קריאת מבנה חלון"
        if p.get("query"):
            return "חיפוש וצילום בחלון"
        return "סריקה וצילום חלון"
    if act in ("ReadFile", "read_file"):
        path_val = str(p.get("path") or "").strip().lower()
        if any(path_val.endswith(ext) for ext in _MEDIA_EXTS):
            return "קריאת קובץ מדיה"
        return "קריאת קובץ"
    if act == "click":
        btn = str(p.get("button") or "").strip().lower()
        try:
            cnt = int(p.get("count") or p.get("clicks") or 1)
        except Exception:
            cnt = 1
        if btn == "right":
            return "קליק ימני"
        if cnt >= 2:
            return "לחיצה כפולה"
        if p.get("element_token"):
            return "לחיצה על רכיב"
        return "לחיצה בעכבר"
    if act == "manage_task":
        op = str(p.get("operation") or p.get("action") or "").strip().lower()
        op_map = {
            "list": "בדיקת משימות רקע",
            "status": "בדיקת סטטוס משימה",
            "logs": "קריאת יומן משימה",
            "send_input": "שליחת קלט למשימה",
            "kill": "עצירת משימת רקע",
        }
        return op_map.get(op, "ניהול משימת רקע")
    if act == "run_steps":
        return "הרצת רצף פעולות ואימות" if p.get("observe") else "הרצת רצף פעולות"
    if act == "browser_pointer":
        pa = str(p.get("action") or "").strip().lower()
        pa_map = {
            "scroll": "גלילה בדף אינטרנט",
            "hover": "ריחוף עכבר בדף",
            "drag": "גרירה בדף אינטרנט",
            "right_click": "קליק ימני בדף אינטרנט",
        }
        return pa_map.get(pa, "פעולת עכבר בדף אינטרנט")
    if act == "apps":
        if p.get("launch"):
            return "הפעלת ובחירת אפליקציה"
        if p.get("select") is not None:
            return "בחירת אפליקציה לשליטה"
        return "רשימת אפליקציות פתוחות"
    if act == "computer":
        if p.get("stop"):
            return "סיום שליטה באפליקציה"
        acts = p.get("actions")
        if isinstance(acts, list) and acts:
            return f"ביצוע {len(acts)} פעולות בחלון"
        return "תצפית וצילום חלון (WGC)"
    if act in ("browser", "recording"):
        sub = str(p.get("action") or "").strip()
        if sub in ACTION_LABELS_HE:
            return ACTION_LABELS_HE[sub]
    return ACTION_LABELS_HE.get(act, f"פעולת מערכת ({act})")


def _format_target(act: str, params: dict[str, Any]) -> str:
    for key in ("path", "command", "url", "target", "app", "name", "task_id", "query", "menu_path", "key"):
        val = params.get(key)
        if val is not None and str(val).strip():
            txt = str(val).strip()
            if key == "path" and len(txt) > 54:
                return "..." + txt[-51:]
            return txt[:72] + ("..." if len(txt) > 72 else "")
    if isinstance(params.get("keys"), list) and params.get("keys"):
        return "+".join(str(k) for k in params["keys"])
    if params.get("element_token"):
        return f"רכיב {params.get('element_token')}"
    if "x" in params and "y" in params:
        return f"({params.get('x')}, {params.get('y')})"
    if params.get("pid") is not None and str(params.get("pid")).strip():
        return f"חלון {params.get('pid')}"
    if "window_id" in params:
        return f"חלון {params.get('window_id')}"
    return "-"


class ControlBridgeRuntime:
    """Holds shared singletons, live telemetry, and tool policy state for the HTTP bridge & UI."""

    def __init__(self, cfg: ServerConfig):
        self.cfg = cfg
        self.backup_hook = BackupHook(cfg.backups_dir)
        self.env_tools = LocalEnvironmentToolset(
            workspace_dir=cfg.workspace_dir,
            backup_hook=self.backup_hook,
            default_timeout=cfg.default_exec_timeout,
            max_output_chars=cfg.max_output_chars,
            allow_outside_workspace=cfg.allow_outside_workspace,
        )
        self.cua = CuaDriverAdapter(cfg.cua_driver_exe, cfg.captures_dir)
        self.policy = PolicyEngine(
            initial_mode=cfg.safety_mode,
            allowed_tools=cfg.allowed_tools,
            disabled_tools=cfg.disabled_tools,
            confirm_tools=cfg.confirm_tools,
        )
        self.agent = InteractionsAgentLoop(
            env_tools=self.env_tools,
            cua=self.cua,
            policy=self.policy,
        )
        self.tokens = TokenVault(cfg.tokens_file, cfg.legacy_tokens_file)
        self._logs: deque[str] = deque(maxlen=250)
        self._log_lock = threading.Lock()
        self._log_file = cfg.logs_dir / "cua-control.log"
        self._log_queue: queue.SimpleQueue[tuple[str, str]] = queue.SimpleQueue()
        self._log_dir_ready = False
        self._log_write_count = 0
        self._start_log_writer()
        self.updater = UpdateManager(log_fn=self.log)
        self.container_sync = ContainerSyncMonitor(cfg=cfg, log_fn=self.log)
        self._advice_notes: deque[str] = deque(maxlen=50)
        self._command_queue: list[dict[str, Any]] = []
        self._queue_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.execution_state: str = "running"  # "running" | "paused" | "stopped"
        self.current_action: dict[str, Any] = {"action": None, "target": None, "started_at": None}
        self.last_extension_ping: float | None = None
        self.agent_browser_active: bool = False
        self.agent_browser_url: str = ""
        self.agent_browser_account_id: str = ""
        self.agent_browser_seq: int = 0
        self.agent_browser_close_seq: int = 0
        self.agent_browser_last_ts: float | None = None
        self._prev_chat_running: bool = False
        self._last_done_alert_ts: float = 0.0
        self._last_done_alert_sig: str = ""
        self._computer_selected_pid: int = 0
        self._computer_selected_hwnds: set[int] = set()
        self._active_cua_sessions: set[str] = set()
        self._existing_profile_browsers: dict[str, tuple[set[int], set[int]]] = {}
        self._last_cua_action_ts: float = 0.0
        self._cua_cache: dict[str, Any] = {}
        self._cua_cache_ts: float = 0.0
        self._confirmation_callbacks: list[Any] = []
        self._confirmation_resolved_callbacks: list[Any] = []
        self._cb_lock = threading.Lock()
        self.cloud = CloudRelayManager(
            cfg=cfg,
            execute_fn=self.execute_action,
            pc_info_fn=self.get_pc_info_snapshot,
            log_fn=self.log,
            on_connected_fn=self._on_cloud_connected,
            on_binary_capability_fn=self._on_cloud_binary_capability,
        )
        self.accounts = AccountPoolManager(
            cfg=cfg,
            log_fn=self.log,
            on_cloud_switch=self._on_account_cloud_switch,
        )
        self.triggers = TriggerManager(
            cfg=cfg,
            account_pool=self.accounts,
            is_execution_allowed_fn=self.get_execution_state,
            log_fn=self.log,
            cloud_wait_fn=self._wait_cloud_connected,
            on_trigger_dispatched=self._on_trigger_dispatched,
            dispatch_trigger_docked_fn=self._dispatch_trigger_docked,
        )
        self.triggers.start()
        self._start_task_completion_watcher()

    @property
    def chat_bridge(self) -> StudioChatBridge:
        return self.accounts.get_active_bridge(ensure_window=False)

    def _get_sync_scope(self) -> tuple[str, str]:
        acc_id = "default"
        studio_u = str(getattr(self.cfg, "studio_url", "") or "").strip()
        try:
            accs = getattr(self, "accounts", None)
            if accs is not None:
                acc_id = str(getattr(accs, "active_account_id", "") or "").strip() or "default"
                acc = accs.resolve_account(acc_id)
                if acc and acc.get("studio_url"):
                    studio_u = str(acc.get("studio_url") or "").strip()
                br = getattr(accs, "_bridges", {}).get(acc_id)
                if br is not None:
                    cur_u = str(getattr(br, "current_page_url", "") or "").strip()
                    if "/apps/" in cur_u:
                        studio_u = cur_u
                    elif not studio_u:
                        studio_u = str(getattr(br, "studio_url", "") or "").strip()
        except Exception:
            pass
        return acc_id, studio_u

    def _on_cloud_binary_capability(self, origin: str, supports_binary: bool | None) -> None:
        try:
            acc_id, studio_u = self._get_sync_scope()
            self.container_sync.set_binary_capability(
                origin,
                supports_binary,
                account_id=acc_id,
                studio_url=studio_u,
            )
        except Exception:
            pass

    def _on_cloud_connected(self, origin: str) -> None:
        try:
            acc_id, studio_u = self._get_sync_scope()
            self.container_sync.trigger_check_async(
                server_url=origin,
                force=True,
                account_id=acc_id,
                studio_url=studio_u,
            )
        except Exception:
            pass

    def _attach_pending_hints(self, act: str, res: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(res, dict) or act == "command_ack":
            return res
        hints: list[str] = []
        try:
            while self._advice_notes:
                note = str(self._advice_notes.popleft() or "").strip()
                if note:
                    hints.append(note)
        except Exception:
            pass
        try:
            srv_url = getattr(self.cloud, "server_url", "") or ""
            if srv_url:
                acc_id, studio_u = self._get_sync_scope()
                self.container_sync.trigger_check_async(
                    server_url=srv_url,
                    force=False,
                    account_id=acc_id,
                    studio_url=studio_u,
                )
                upd_dir = self.container_sync.get_pending_directive(
                    srv_url,
                    account_id=acc_id,
                    studio_url=studio_u,
                )
                if upd_dir:
                    hints.append(upd_dir)
        except Exception:
            pass
        if hints:
            existing = res.get("pendingHints")
            merged = list(existing) if isinstance(existing, list) else []
            merged.extend(hints)
            res["pendingHints"] = merged
        return res

    def _wait_cloud_connected(self, timeout_sec: float = 5.0) -> bool:
        deadline = time.time() + max(0.5, float(timeout_sec or 5.0))
        while time.time() < deadline:
            try:
                if bool(getattr(self.cloud, "connected", False)):
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        return bool(getattr(self.cloud, "connected", False))

    def _dispatch_trigger_docked(
        self,
        account_id: str,
        prompt: str,
        *,
        chat_mode: str = "existing",
        chat_title: str = "",
        bound_first_prompt: str = "",
        on_bound_chat: Any = None,
    ) -> dict[str, Any]:
        try:
            dapi = getattr(self, "desktop_api", None)
            if dapi is not None and hasattr(dapi, "dispatch_trigger_to_docked_chat"):
                return dapi.dispatch_trigger_to_docked_chat(
                    account_id,
                    prompt,
                    chat_mode=chat_mode,
                    chat_title=chat_title,
                    bound_first_prompt=bound_first_prompt,
                    on_bound_chat=on_bound_chat,
                )
        except Exception as exc:
            self.log(f"שגיאה בשליחת טריגר ישירות לצ׳אט המשובץ: {exc}")
        return {"handled": False}

    def _on_trigger_dispatched(self, account_id: str, chat_title: str, chat_mode: str) -> None:
        try:
            dapi = getattr(self, "desktop_api", None)
            if dapi is not None and hasattr(dapi, "sync_docked_trigger_chat"):
                dapi.sync_docked_trigger_chat(account_id, chat_title, chat_mode)
        except Exception:
            pass

    def _on_account_cloud_switch(self, server_url: str, pin: str) -> None:
        try:
            norm = normalize_server_url(server_url)
            if not norm:
                return
            self.cloud.connect(norm, str(pin or "").strip(), wait_sec=2.0)
        except Exception as exc:
            self.log(f"שגיאה בהחלפת חיבור הענן לחשבון: {exc}")

    def _start_log_writer(self) -> None:
        def _writer() -> None:
            while True:
                try:
                    first = self._log_queue.get()
                    batch = [first]
                    while True:
                        try:
                            batch.append(self._log_queue.get_nowait())
                        except queue.Empty:
                            break
                    with self._log_lock:
                        if not self._log_dir_ready:
                            self.cfg.logs_dir.mkdir(parents=True, exist_ok=True)
                            self._log_dir_ready = True
                        self._log_write_count += len(batch)
                        if self._log_write_count >= 50:
                            self._log_write_count = 0
                            if self._log_file.exists() and self._log_file.stat().st_size > 2 * 1024 * 1024:
                                tail = self._log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
                                self._log_file.write_text("\n".join(tail) + "\n", encoding="utf-8")
                        with open(self._log_file, "a", encoding="utf-8") as fp:
                            fp.writelines(f"[{ds}] {msg}\n" for ds, msg in batch)
                except Exception:
                    time.sleep(0.1)

        threading.Thread(target=_writer, daemon=True, name="log-writer").start()

    def log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"● {stamp} {message}"
        self._logs.append(line)
        try:
            self._log_queue.put((time.strftime("%Y-%m-%d %H:%M:%S"), message))
        except Exception:
            pass

    def clear_logs(self) -> None:
        self._logs.clear()

    def note_extension_ping(self) -> None:
        with self._state_lock:
            self.last_extension_ping = time.time()

    def get_execution_state(self) -> str:
        with self._state_lock:
            return self.execution_state

    def register_confirmation_callback(self, cb: Any) -> None:
        if not callable(cb):
            return
        with self._cb_lock:
            if cb not in self._confirmation_callbacks:
                self._confirmation_callbacks.append(cb)

    def register_confirmation_resolved_callback(self, cb: Any) -> None:
        if not callable(cb):
            return
        with self._cb_lock:
            if cb not in self._confirmation_resolved_callbacks:
                self._confirmation_resolved_callbacks.append(cb)

    def _notify_confirmation_resolved(self, cid: str, confirmed: bool) -> None:
        with self._cb_lock:
            callbacks = list(self._confirmation_resolved_callbacks)
        if not callbacks:
            return
        def _dispatch() -> None:
            for cb in callbacks:
                try:
                    cb(str(cid or ""), bool(confirmed))
                except Exception:
                    pass
        threading.Thread(target=_dispatch, daemon=True, name="conf-dismiss").start()

    def _win32_messagebox_direct(self, title: str, body: str, *, yes_no: bool = False, icon: str = "info", default_no: bool = False, timeout_ms: int = 45000) -> int:
        if sys.platform != "win32":
            return 6 if not yes_no else 7
        import ctypes
        user32 = ctypes.windll.user32
        flags = 0x00000004 if yes_no else 0x00000000
        flags |= 0x00000030 if icon == "warning" else (0x00000010 if icon == "error" else (0x00000020 if icon == "question" else 0x00000040))
        if yes_no and default_no:
            flags |= 0x00000100
        flags |= 0x00040000 | 0x00010000 | 0x00080000 | 0x00100000
        fn_t = getattr(user32, "MessageBoxTimeoutW", None)
        if fn_t is not None and int(timeout_ms) > 0:
            try:
                fn_t.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
                fn_t.restype = ctypes.c_int
                return int(fn_t(None, str(body), str(title), flags, 0, int(timeout_ms)))
            except Exception:
                pass
        fn_b = user32.MessageBoxW
        fn_b.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        fn_b.restype = ctypes.c_int
        return int(fn_b(None, str(body), str(title), flags))

    def _trigger_task_completed_alert(self, summary_text: str = "", *, status: str = "success", details: str = "", source: str = "chat") -> None:
        if not bool(getattr(self.cfg, "task_complete_notify", True)):
            return
        clean_sum = str(summary_text or "המשימה הסתיימה בהצלחה.").strip()
        sig = f"{status}:{clean_sum[:80]}"
        now = time.time()
        with self._state_lock:
            if (now - self._last_done_alert_ts) < 4.5 and self._last_done_alert_sig == sig:
                return
            self._last_done_alert_ts = now
            self._last_done_alert_sig = sig
        d_api = getattr(self, "desktop_api", None)
        if d_api is not None and hasattr(d_api, "notify_task_completed"):
            d_api.notify_task_completed({"summary": clean_sum, "status": status, "details": details, "source": source})

    def _start_task_completion_watcher(self) -> None:
        def _watch() -> None:
            while True:
                time.sleep(1.2)
                try:
                    chat_summary = self.chat_bridge.get_summary()
                    d_api = getattr(self, "desktop_api", None)
                    docked_summary = (
                        d_api.get_docked_chat_running_state()
                        if (d_api is not None and hasattr(d_api, "get_docked_chat_running_state"))
                        else {"running": False, "title": ""}
                    )
                    is_chat_running = bool(chat_summary.get("running")) or bool(docked_summary.get("running"))
                    just_finished = False
                    with self._state_lock:
                        if self._prev_chat_running and not is_chat_running:
                            just_finished = True
                            if bool(getattr(self.cfg, "auto_close_agent_browser", False)) and self.agent_browser_active:
                                self.agent_browser_close_seq += 1
                                self.agent_browser_active = False
                        self._prev_chat_running = is_chat_running
                    if just_finished:
                        self._cleanup_cua_after_task()
                        chat_title = str(docked_summary.get("title") or chat_summary.get("active_title") or "").strip()
                        msg = f"המשימה בצ׳אט הושלמה" + (f": {chat_title}" if chat_title else ".")
                        self.log(msg)
                        self._trigger_task_completed_alert(msg, status="success", source="chat")
                except Exception:
                    pass
        threading.Thread(target=_watch, daemon=True, name="task-done-watch").start()

    def _record_existing_profile_browser(self, session_name: str, pids: set[int], hwnds: set[int]) -> None:
        clean_p = {int(x) for x in pids if x}
        clean_h = {int(x) for x in hwnds if x}
        if not clean_p and not clean_h:
            return
        sess_key = str(session_name or "default").strip().lower() or "default"
        with self._state_lock:
            prev_p, prev_h = self._existing_profile_browsers.get(sess_key, (set(), set()))
            self._existing_profile_browsers[sess_key] = (prev_p | clean_p, prev_h | clean_h)

    def _call_end_session_guarded(self, args: dict[str, Any]) -> dict[str, Any]:
        sess_key = str(args.get("session") or "default").strip().lower() or "default"
        td_pids: set[int] = set()
        td_hwnds: set[int] = set()
        with self._state_lock:
            owned = self._existing_profile_browsers.pop(sess_key, None)
            if owned is not None:
                o_pids, o_hwnds = owned
                other_pids: set[int] = set()
                other_hwnds: set[int] = set()
                for _op, _oh in self._existing_profile_browsers.values():
                    other_pids.update(_op)
                    other_hwnds.update(_oh)
                td_pids = {int(p) for p in o_pids if int(p) not in other_pids}
                td_hwnds = {int(h) for h in o_hwnds if int(h) not in other_hwnds}
        d_api = getattr(self, "desktop_api", None)
        td_handle = None
        if (td_pids or td_hwnds) and d_api is not None and hasattr(d_api, "start_browser_teardown_guard"):
            try:
                td_handle = d_api.start_browser_teardown_guard(pids=td_pids, hwnds=td_hwnds)
            except Exception:
                td_handle = None
        try:
            return self.cua.call_tool("end_session", args)
        finally:
            if td_handle is not None and hasattr(d_api, "stop_browser_teardown_guard"):
                try:
                    d_api.stop_browser_teardown_guard(td_handle, settle_sec=6.0)
                except Exception:
                    pass

    def _cleanup_cua_after_task(self) -> None:
        """Auto-release any forgotten computer selection, named cua-driver session, and window guard when chat finishes."""
        def _do_cleanup() -> None:
            time.sleep(0.4)
            with self._state_lock:
                if self._prev_chat_running:
                    return
                # Skip if a tool call literally just ran (prevents cutting off a mid-turn UI flicker)
                if (time.time() - self._last_cua_action_ts) < 1.5:
                    return
                had_computer = bool(self._computer_selected_pid or self._computer_selected_hwnds)
                sessions = sorted(self._active_cua_sessions)
                self._computer_selected_pid = 0
                self._computer_selected_hwnds.clear()
                self._active_cua_sessions.clear()
            cleaned: list[str] = []
            if had_computer:
                try:
                    self.cua.call_tool("computer", {"stop": True})
                    cleaned.append("computer:stop")
                except Exception:
                    pass
            for sess in sessions:
                try:
                    self._call_end_session_guarded({"session": sess})
                    cleaned.append(f"end_session:{sess}")
                except Exception:
                    pass
            d_api = getattr(self, "desktop_api", None)
            if d_api is not None and hasattr(d_api, "untrack_agent_windows"):
                try:
                    d_api.untrack_agent_windows(clear_all=True)
                except Exception:
                    pass
            if cleaned:
                summary = ", ".join(cleaned)
                self.log(f"ניקוי אוטומטי בסיום משימה: {summary}")
        threading.Thread(target=_do_cleanup, daemon=True, name="cua-task-cleanup").start()

    def _check_focus_steal_gate(self, act: str, act_he: str, params: dict[str, Any], *, confirmation_id: str | None, explicit_confirmed: bool) -> dict[str, Any] | None:
        bg_guard = bool(getattr(self.cfg, "agent_background_launch", True))
        is_focus, reason = detect_focus_steal(act, params, agent_background_launch=bg_guard)
        if not is_focus or explicit_confirmed or confirmation_id:
            if is_focus and (explicit_confirmed or confirmation_id):
                self._untrack_guard_from_params(params, claim=True)
            return None
        pol = str(getattr(self.cfg, "focus_steal_policy", "ask") or "ask").strip().lower()
        if pol == "allow":
            return None
        if pol == "block":
            self.log(f"נחסמה גניבת פוקוס (מצב רקע בלבד): {act_he} — {reason}")
            return {
                "success": False,
                "status": "denied",
                "code": "focus_steal_blocked",
                "error": f"Focus stealing is blocked by policy (focus_steal_policy=block): {reason}",
            }
        target_str = _format_target(act, params)
        hint_lines = [f"פעולה: {act_he}", f"סיבה: {reason}"]
        if target_str and target_str != "-":
            hint_lines.append(f"יעד: {target_str}")
        conf = self.policy.create_pending_confirmation(
            act,
            hint="\n".join(hint_lines),
            kind="focus_steal",
            title_he="נדרש אישור מעבר לחזית (פוקוס)",
            payload={"tool": act, "args": params, "kind": "focus_steal", "reason": reason, "target": target_str},
        )
        conf_dump = conf.model_dump()
        self.log(f"ממתין לאישור מעבר לחזית (פוקוס) בתוכנה ובהתראה: {act_he}")
        self._notify_confirmation_required(conf_dump)
        decision = self.policy.wait_for_confirmation(
            conf.confirmation_id,
            timeout_s=45.0,
            stop_check=lambda: self.get_execution_state() == "stopped",
        )
        if decision is None:
            self.policy.resolve_confirmation(conf.confirmation_id, confirmed=False)
            self._notify_confirmation_resolved(conf.confirmation_id, False)
            self.log(f"בקשת אישור מעבר לחזית פגה (ללא תגובה): {act_he}")
            return {
                "success": False,
                "status": "denied",
                "code": "focus_steal_denied_by_user",
                "error": f"Focus-stealing approval timed out without user confirmation: {reason}",
            }
        if decision is True:
            self.log(f"גניבת פוקוס אושרה ע\"י המשתמש: {act_he}")
            self._untrack_guard_from_params(params, claim=True)
            return None
        self.log(f"גניבת פוקוס נדחתה ע\"י המשתמש: {act_he}")
        return {
            "success": False,
            "status": "denied",
            "code": "focus_steal_denied_by_user",
            "error": f"User denied focus-stealing action: {reason}",
        }

    @staticmethod
    def _get_browser_prepare_ctx(act: str, params: dict[str, Any]) -> tuple[bool, bool, dict[str, Any]]:
        a = (act or "").strip().lower()
        p = params if isinstance(params, dict) else {}
        is_prep = False
        prep_args: dict[str, Any] = {}
        if a == "browser_prepare":
            is_prep = True
            prep_args = p
        elif a == "browser" and str(p.get("action") or "").strip().lower() in ("browser_prepare", "prepare"):
            is_prep = True
            prep_args = p.get("arguments") if isinstance(p.get("arguments"), dict) else p
        strat = prep_args.get("strategy") if isinstance(prep_args, dict) else None
        is_existing = is_prep and isinstance(strat, dict) and str(strat.get("kind") or "").strip().lower() == "existing_profile"
        return is_prep, is_existing, prep_args

    def _check_browser_consent_gate(self, act: str, act_he: str, params: dict[str, Any], *, confirmation_id: str | None, explicit_confirmed: bool) -> tuple[dict[str, Any] | None, bool]:
        _is_prep, is_existing, _prep_args = self._get_browser_prepare_ctx(act, params)
        if not is_existing:
            return None, False
        if explicit_confirmed or confirmation_id:
            return None, True
        target_str = _format_target(act, params)
        hint_lines = [
            "הסוכן מבקש להפעיל חיבור שליטה על חלון הדפדפן הפתוח.",
            "לחיצה על 'אשר' תאשר אוטומטית את חלונית ההרשאה בדפדפן ותחזיר אותך לחלון הקודם.",
        ]
        if target_str and target_str != "-":
            hint_lines.append(f"יעד: {target_str}")
        conf = self.policy.create_pending_confirmation(
            act,
            hint="\n".join(hint_lines),
            kind="browser_consent",
            title_he="נדרש אישור השתלטות על הדפדפן",
            payload={"tool": act, "args": params, "kind": "browser_consent", "target": target_str},
        )
        conf_dump = conf.model_dump()
        self.log(f"ממתין לאישור השתלטות על הדפדפן בתוכנה ובהתראה: {act_he}")
        self._notify_confirmation_required(conf_dump)
        decision = self.policy.wait_for_confirmation(
            conf.confirmation_id,
            timeout_s=60.0,
            stop_check=lambda: self.get_execution_state() == "stopped",
        )
        if decision is None:
            self.policy.resolve_confirmation(conf.confirmation_id, confirmed=False)
            self._notify_confirmation_resolved(conf.confirmation_id, False)
            self.log(f"בקשת אישור השתלטות על הדפדפן פגה (ללא תגובה): {act_he}")
            return {
                "success": False,
                "status": "denied",
                "code": "browser_consent_denied_by_user",
                "error": "Browser takeover approval timed out without user confirmation.",
            }, False
        if decision is True:
            self.log(f"השתלטות על הדפדפן אושרה ע\"י המשתמש — מאשר אוטומטית בדפדפן: {act_he}")
            return None, True
        self.log(f"השתלטות על הדפדפן נדחתה ע\"י המשתמש: {act_he}")
        return {
            "success": False,
            "status": "denied",
            "code": "browser_consent_denied_by_user",
            "error": "User denied browser takeover approval.",
        }, False

    def _notify_confirmation_required(self, conf_dict: dict[str, Any]) -> None:
        with self._cb_lock:
            callbacks = list(self._confirmation_callbacks)
        if not callbacks:
            return
        def _dispatch() -> None:
            for cb in callbacks:
                try:
                    cb(dict(conf_dict))
                except Exception:
                    pass
        threading.Thread(target=_dispatch, daemon=True, name="conf-notify").start()

    def set_safety_mode_direct(self, mode: str) -> str:
        norm = self.policy.set_mode(str(mode or "full_access"))
        self.cfg.safety_mode = norm
        try:
            save_config(self.cfg)
        except Exception:
            pass
        self.log(f"מצב הרשאות עודכן: {'מצב בטוח' if norm == 'safe' else 'גישה מלאה'}")
        return norm

    def set_execution_state(self, state: str) -> str:
        norm = str(state).strip().lower()
        if norm not in ("running", "paused", "stopped"):
            raise ValueError(f"Unsupported execution_state: {state}")
        with self._state_lock:
            self.execution_state = norm
        he_map = {"running": "פעיל", "paused": "מושהה", "stopped": "עצור"}
        self.log(f"מצב פעולת השרת עודכן: {he_map.get(norm, norm)}")
        return norm

    def _get_cached_driver_meta(self, *, force: bool = False) -> dict[str, Any]:
        now = time.time()
        cua_busy = bool(getattr(self.cua, "_lock", None) is not None and self.cua._lock.locked())
        if not force and self._cua_cache and ((now - self._cua_cache_ts) < 12.0 or cua_busy):
            return dict(self._cua_cache)
        if not force and cua_busy:
            return {
                "cua_connected": True,
                "cua_version": "",
                "resolution": [1680, 1050],
                "driver_config": {},
            }
        cua_connected = False
        cua_version = ""
        sw, sh = 1680, 1050
        driver_cfg: dict[str, Any] = {}
        try:
            scr = self.cua.call_tool("get_screen_size", {})
            if scr.get("success"):
                cua_connected = True
                sw = int(scr.get("width") or 1680)
                sh = int(scr.get("height") or 1050)
            gcfg = self.cua.call_tool("get_config", {})
            if gcfg.get("success"):
                cua_connected = True
                driver_cfg = gcfg.get("structuredContent") or gcfg
                cua_version = str(driver_cfg.get("version") or "")
        except Exception:
            cua_connected = False
        meta = {
            "cua_connected": cua_connected,
            "cua_version": cua_version,
            "resolution": [sw, sh],
            "driver_config": driver_cfg,
        }
        self._cua_cache = meta
        self._cua_cache_ts = now
        return dict(meta)

    def get_pc_info_snapshot(self) -> dict[str, Any]:
        return {
            "server": "cua-control-server",
            "driver": "cua-driver",
            "version": APP_VERSION,
            "app_version": APP_VERSION,
            "port": self.cfg.port,
            "os": sys.platform,
            "platform": sys.platform,
            "hostname": socket.gethostname(),
            "safety_mode": self.policy.mode,
            "execution_state": self.get_execution_state(),
        }

    @staticmethod
    def _extract_agent_browser_url(params: dict[str, Any], res: dict[str, Any]) -> str:
        candidates: list[Any] = [params.get("url")]
        containers = [res]
        sc = res.get("structuredContent")
        if isinstance(sc, dict):
            containers.append(sc)
        for box in containers:
            for k in ("url", "active_url", "current_url", "final_url"):
                candidates.append(box.get(k))
            page_obj = box.get("page")
            if isinstance(page_obj, dict):
                candidates.append(page_obj.get("url"))
            tabs = box.get("tabs")
            if isinstance(tabs, list):
                for t in tabs:
                    if isinstance(t, dict) and t.get("active") is True:
                        candidates.append(t.get("url"))
                for t in tabs:
                    if isinstance(t, dict):
                        candidates.append(t.get("url"))
        for c in candidates:
            s = str(c or "").strip()
            if s.startswith("http://") or s.startswith("https://"):
                return s
        return ""

    def _resolve_agent_browser_account(self, params: dict[str, Any], res: dict[str, Any], explicit_account_id: str = "") -> str:
        candidates = [
            explicit_account_id,
            params.get("account_id"),
            params.get("id"),
            params.get("account"),
            params.get("profile_name"),
            res.get("account_id"),
        ]
        for cand in candidates:
            key = str(cand or "").strip()
            if not key or key == "__active__":
                continue
            acc = self.accounts.resolve_account(key)
            if acc and acc.get("id"):
                return str(acc["id"])
        return str(self.accounts.active_account_id or "default")

    def _note_agent_browser(self, act: str, params: dict[str, Any], res: dict[str, Any], *, account_id: str = "") -> None:
        eff_act = act
        eff_params = params
        if act == "browser":
            sub_a = str(params.get("action") or "").strip().lower()
            if not sub_a:
                return
            eff_act = sub_a
            eff_params = params.get("arguments") if isinstance(params.get("arguments"), dict) else params
        browser_tools = {
            "browser_navigate",
            "browser_click",
            "browser_type",
            "browser_select",
            "browser_pointer",
            "browser_set_input_files",
            "browser_download",
            "browser_dialog",
            "page",
            "account_chat_navigate",
        }
        if eff_act not in browser_tools and eff_act != "get_browser_state":
            return
        status_low = str(res.get("status") or "").strip().lower()
        effect_low = str(res.get("effect") or "").strip().lower()
        ok = bool(res.get("success", False)) and status_low != "refused" and effect_low != "refused"
        url = self._extract_agent_browser_url(eff_params, res)
        if not ok and eff_act not in ("browser_navigate", "account_chat_navigate"):
            return
        low_url = str(url or "").lower()
        if any(h in low_url for h in ("aistudio.google.com", "accounts.google.com", "consent.google.com", "about:", "chrome://", "edge://")):
            return
        if eff_act == "account_chat_navigate" and not low_url:
            return
        if eff_act == "get_browser_state":
            if not url or not self.agent_browser_active or url == self.agent_browser_url:
                return
        if not url and not self.agent_browser_url:
            return
        acc_id = self._resolve_agent_browser_account(eff_params, res, explicit_account_id=account_id)
        with self._state_lock:
            is_nav = eff_act in ("browser_navigate", "account_chat_navigate")
            changed_url = bool(url and url != self.agent_browser_url)
            should_bump = is_nav or (not self.agent_browser_active) or changed_url
            self.agent_browser_active = True
            self.agent_browser_last_ts = time.time()
            self.agent_browser_account_id = acc_id
            if should_bump:
                self.agent_browser_seq += 1
            if url:
                self.agent_browser_url = url

    def needs_onboarding(self) -> bool:
        if getattr(self.cfg, "onboarding_completed", False):
            return False
        try:
            accs = self.accounts.list_accounts().get("accounts") or []
            if len(accs) > 1:
                return False
            for a in accs:
                if str(a.get("cloud_server_url") or "").strip():
                    return False
        except Exception:
            pass
        return True

    def get_ui_state(self) -> dict[str, Any]:
        meta = self._get_cached_driver_meta()
        now = time.time()
        with self._state_lock:
            exec_state = self.execution_state
            cur_act = dict(self.current_action)
            ext_ping = self.last_extension_ping
        ext_age = round(now - ext_ping, 1) if ext_ping is not None else None
        chrome_connected = ext_age is not None and ext_age <= 20.0
        os_label = "macOS" if sys.platform == "darwin" else ("Windows" if sys.platform == "win32" else sys.platform)
        rules = self.policy.get_tool_rules()
        chat_summary = self.chat_bridge.get_summary()
        d_api = getattr(self, "desktop_api", None)
        login_state = d_api.get_google_login_state() if (d_api is not None and hasattr(d_api, "get_google_login_state")) else {}
        return {
            "success": True,
            "execution_state": exec_state,
            "current_action": cur_act,
            "safety_mode": self.policy.mode,
            "chrome_connected": chrome_connected,
            "chrome_last_seen_sec": ext_age,
            "cua_connected": meta["cua_connected"],
            "cua_version": meta["cua_version"] or "0.72.0",
            "os_label": os_label,
            "platform": sys.platform,
            "hostname": socket.gethostname(),
            "port": self.cfg.port,
            "resolution": meta["resolution"],
            "logs": list(self._logs),
            "pending_confirmations": self.policy.list_pending(),
            "advice_notes_count": len(self._advice_notes),
            "disabled_tools_count": len(rules["disabled_tools"]),
            "confirm_tools_count": len(rules["confirm_tools"]),
            "cloud": self.cloud.get_status(),
            "chat": chat_summary,
            "accounts": self.accounts.list_accounts(),
            "active_account_id": self.accounts.active_account_id,
            "auto_provision": (
                self.desktop_api.get_auto_provision_status().get("job")
                if getattr(self, "desktop_api", None) is not None and hasattr(self.desktop_api, "get_auto_provision_status")
                else None
            ),
            "google_login_state": login_state,
            "triggers_count": len(self.triggers._triggers),
            "agent_browser_active": self.agent_browser_active,
            "agent_browser_url": self.agent_browser_url,
            "agent_browser_account_id": self.agent_browser_account_id,
            "agent_browser_seq": self.agent_browser_seq,
            "agent_browser_close_seq": self.agent_browser_close_seq,
            "agent_browser_last_ts": self.agent_browser_last_ts,
            "app_version": APP_VERSION,
            "data_dir": str(self.cfg.base_dir),
            "update": self.updater.get_status(),
            "auto_start_windows": bool(self.cfg.auto_start_windows),
            "minimize_to_tray": bool(self.cfg.minimize_to_tray),
            "auto_close_agent_browser": bool(getattr(self.cfg, "auto_close_agent_browser", False)),
            "focus_steal_policy": str(getattr(self.cfg, "focus_steal_policy", "ask") or "ask"),
            "task_complete_notify": bool(getattr(self.cfg, "task_complete_notify", True)),
            "agent_background_launch": bool(getattr(self.cfg, "agent_background_launch", True)),
            "onboarding_completed": bool(self.cfg.onboarding_completed),
            "voice_hotkey_enabled": bool(getattr(self.cfg, "voice_hotkey_enabled", True)),
            "voice_hotkey_key": str(getattr(self.cfg, "voice_hotkey_key", "ctrl_double") or "ctrl_double"),
            "voice_send_delay_ms": max(500, min(4000, int(getattr(self.cfg, "voice_send_delay_ms", 1500) or 1500))),
            "voice_hotkey_global": bool(getattr(self.cfg, "voice_hotkey_global", True)),
            "needs_onboarding": self.needs_onboarding(),
        }

    def get_full_tool_catalog(self) -> list[dict[str, Any]]:
        known: dict[str, dict[str, Any]] = {}
        for item in TOOL_CATALOG:
            entry = dict(item)
            entry["permission"] = self.policy.get_tool_permission(entry["name"])
            known[entry["name"]] = entry
        try:
            live = self.cua.list_tools()
            for t in live.get("tools") or []:
                name = str(t.get("name") or "").strip()
                if not name:
                    continue
                if name not in known:
                    known[name] = {
                        "name": name,
                        "category": "מערכת והגדרות דרייבר",
                        "description": str(t.get("description") or "").splitlines()[0][:100] or "כלי דרייבר",
                        "mutating": name not in READ_ONLY_TOOLS,
                        "permission": self.policy.get_tool_permission(name),
                    }
        except Exception:
            pass
        return list(known.values())

    def _wait_if_paused_or_stopped(self, act: str) -> dict[str, Any] | None:
        if act in DIAGNOSTIC_PASSTHROUGH_ACTIONS:
            return None
        deadline = time.time() + 120.0
        while True:
            st = self.get_execution_state()
            if st == "running":
                return None
            if st == "stopped":
                return {
                    "success": False,
                    "status": "stopped",
                    "error": "השליטה בסוכן נעצרה זמנית מתוך ממשק השליטה.",
                }
            if time.time() >= deadline:
                return {
                    "success": False,
                    "status": "paused",
                    "error": "הסוכן נמצא במצב השהיה (Paused).",
                }
            time.sleep(0.2)

    def execute_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        act = (action or "").strip()
        if not act:
            return {"success": False, "error": "Missing `action`."}

        if act == "command_ack":
            if bool(params.get("container_updated") or params.get("ack_container_update")) or str(params.get("kind") or "").strip() == "container_update":
                acc_id, studio_u = self._get_sync_scope()
                ack_res = self.container_sync.ack_update(
                    getattr(self.cloud, "server_url", "") or "",
                    sha=str(params.get("sha") or ""),
                    account_id=str(params.get("account_id") or acc_id),
                    studio_url=str(params.get("studio_url") or studio_u),
                )
                return {"success": True, "status": "ok", "container_update_acked": True, **ack_res}
            return {"success": True, "status": "ok"}

        gate_err = self._wait_if_paused_or_stopped(act)
        if gate_err is not None:
            return gate_err

        confirmation_id = params.get("confirmation_id")
        explicit_confirmed = bool(params.get("confirmed", False))
        _is_prep_req, _is_existing_req, _ = self._get_browser_prepare_ctx(act, params)
        act_he = _action_label_he(act, params)

        if _is_existing_req:
            if self.policy.get_tool_permission(act) == "disabled":
                self.log(f"פעולה נדחתה או חסומה בהגדרות הכלים: {act_he}")
                return {"success": False, "status": "denied", "error": f"Action '{act}' was rejected or disabled."}
        else:
            decision, conf = self.policy.evaluate(
                act,
                params,
                confirmation_id=confirmation_id,
                explicit_confirmed=explicit_confirmed,
            )
            if decision == Decision.ASK_USER and conf is not None:
                conf_dump = conf.model_dump()
                self.log(f"ממתין לאישור משתמש: {act_he} ({_format_target(act, params)})")
                self._notify_confirmation_required(conf_dump)
                return {
                    "success": False,
                    "status": "confirmation_required",
                    "requires_confirmation": True,
                    "tool_confirmation": conf_dump,
                }
            if decision == Decision.DENY:
                self.log(f"פעולה נדחתה או חסומה בהגדרות הכלים: {act_he}")
                return {"success": False, "status": "denied", "error": f"Action '{act}' was rejected or disabled."}

        focus_err = self._check_focus_steal_gate(
            act,
            act_he,
            params,
            confirmation_id=confirmation_id,
            explicit_confirmed=explicit_confirmed,
        )
        if focus_err is not None:
            return focus_err

        track_live = act not in DIAGNOSTIC_PASSTHROUGH_ACTIONS
        if track_live:
            target_str = _format_target(act, params)
            with self._state_lock:
                self.current_action = {"action": act_he, "raw_action": act, "target": target_str, "started_at": time.time()}
            if act not in ("list_windows", "get_screen_size", "get_cursor_position"):
                self.log(f"מבצע: {act_he}" + (f" ({target_str})" if target_str != "-" else ""))

        try:
            res = self._dispatch_action(act, params)
            return self._attach_pending_hints(act, res)
        finally:
            if track_live:
                with self._state_lock:
                    self.current_action = {"action": None, "target": None, "started_at": None}

    def _dispatch_action(self, act: str, params: dict[str, Any]) -> dict[str, Any]:
        # --- Policy & Confirmation management ---
        if act == "get_policy":
            return {
                "success": True,
                "safety_mode": self.policy.mode,
                "pending_confirmations": self.policy.list_pending(),
                "tool_rules": self.policy.get_tool_rules(),
            }
        if act in ("safety_settings", "get_safety_settings"):
            mode = self.policy.mode
            is_safe = mode == "safe"
            return {
                "success": True,
                "perm_mode": "safe" if is_safe else "auto",
                "safety_mode": mode,
                "allow_agent_questions": True,
                "show_summary_popup": bool(getattr(self.cfg, "task_complete_notify", True)),
                "focus_steal_policy": str(getattr(self.cfg, "focus_steal_policy", "ask") or "ask"),
                "task_complete_notify": bool(getattr(self.cfg, "task_complete_notify", True)),
                "agent_background_launch": bool(getattr(self.cfg, "agent_background_launch", True)),
                "tool_rules": self.policy.get_tool_rules(),
                "safe_rules": {
                    "edit_file": is_safe,
                    "write_file": is_safe,
                    "exec": is_safe,
                    "browser_actuation": is_safe,
                },
                "settings": {
                    "mode": "safe" if is_safe else "auto",
                    "allow_agent_questions": True,
                    "show_summary_popup": bool(getattr(self.cfg, "task_complete_notify", True)),
                    "focus_steal_policy": str(getattr(self.cfg, "focus_steal_policy", "ask") or "ask"),
                    "agent_background_launch": bool(getattr(self.cfg, "agent_background_launch", True)),
                    "rules": {
                        "edit_file": is_safe,
                        "write_file": is_safe,
                        "exec": is_safe,
                        "browser_actuation": is_safe,
                    },
                },
            }
        if act == "set_policy":
            mode = self.policy.set_mode(str(params.get("mode", "")))
            self.cfg.safety_mode = mode
            try:
                save_config(self.cfg)
            except Exception:
                pass
            self.log(f"מצב הרשאות עודכן: {'מצב בטוח' if mode == 'safe' else 'גישה מלאה'}")
            return {"success": True, "safety_mode": mode}
        if act == "confirm_action":
            cid = str(params.get("confirmation_id", ""))
            confirmed = bool(params.get("confirmed", False))
            res = self.policy.resolve_confirmation(cid, confirmed=confirmed)
            if res.get("status") == "ok":
                self._notify_confirmation_resolved(cid, confirmed)
                self.log(f"בקשה {cid} {'אושרה' if confirmed else 'נדחתה'} על ידי המשתמש")
            return {"success": res.get("status") == "ok", **res}
        if act == "list_tools":
            catalog = self.get_full_tool_catalog()
            return {"success": True, "count": len(catalog), "tools": catalog}

        # --- Health & System Info ---
        if act == "health_check":
            tel = self.cua.telemetry_status()
            doc = self.cua.doctor()
            scr = self.cua.call_tool("get_screen_size", {})
            return {
                "success": bool(tel.get("disabled") and doc.get("success") and scr.get("success")),
                "port": self.cfg.port,
                "safety_mode": self.policy.mode,
                "telemetry": tel,
                "cua_doctor": doc,
                "screen": scr,
            }

        if act == "get_system_info":
            sw, sh = self.cua.screen_dimensions()
            return {
                "success": True,
                "status": "online",
                "authenticated": True,
                "paired": True,
                "server": "cua-control-server",
                "driver": "cua-driver",
                "version": APP_VERSION,
                "app_version": APP_VERSION,
                "port": self.cfg.port,
                "os": sys.platform,
                "hostname": socket.gethostname(),
                "resolution": [sw, sh],
                "safety_mode": self.policy.mode,
                "execution_state": self.get_execution_state(),
                "has_pil": True,
                "has_uia": True,
                "has_psutil": True,
            }

        # --- EnvironmentToolset (Google ADK tools + helpers + backup) ---
        if act in ("ReadFile", "read_file"):
            use_line_numbers = (
                act == "ReadFile"
                or params.get("start_line") is not None
                or params.get("end_line") is not None
                or bool(params.get("line_numbers", False))
            )
            res = self.env_tools.read_file(
                path=str(params.get("path", "")),
                start_line=params.get("start_line"),
                end_line=params.get("end_line"),
                line_numbers=use_line_numbers,
            )
            return {"success": res.get("status") == "ok", **res}
        if act in ("list_dir", "list_directory"):
            res = self.env_tools.list_dir(str(params.get("path", ".")))
            return {"success": res.get("status") == "ok", **res}
        if act == "find_files":
            res = self.env_tools.find_files(
                pattern=str(params.get("pattern", "*")),
                path=str(params.get("path", ".") or "."),
                max_results=int(params.get("max_results", 200)),
            )
            return {"success": res.get("status") == "ok", **res}
        if act == "grep_search":
            res = self.env_tools.grep_search(
                query=str(params.get("query") or params.get("pattern") or ""),
                path=str(params.get("path") or "."),
                file_filter=params.get("filter"),
                max_matches=int(params.get("max_matches", 100)),
            )
            return {"success": res.get("status") == "ok", **res}

        if act in ("EditFile", "edit_file"):
            old_val = params.get("old_string")
            if old_val is None:
                old_val = params.get("old_str", "")
            new_val = params.get("new_string")
            if new_val is None:
                new_val = params.get("new_str", "")
            res = self.env_tools.edit_file(
                path=str(params.get("path", "")),
                old_string=str(old_val),
                new_string=str(new_val),
            )
            return {"success": res.get("status") == "ok", **res}

        if act == "multi_replace":
            path = str(params.get("path", ""))
            chunks = params.get("chunks") or params.get("replacements") or []
            if not isinstance(chunks, list) or not chunks:
                return {"success": False, "error": "`chunks` or `replacements` list is required."}
            results = []
            for ch in chunks:
                old_val = ch.get("old_string") if ch.get("old_string") is not None else ch.get("old_str", "")
                new_val = ch.get("new_string") if ch.get("new_string") is not None else ch.get("new_str", "")
                step = self.env_tools.edit_file(
                    path=path,
                    old_string=str(old_val),
                    new_string=str(new_val),
                )
                results.append(step)
                if step.get("status") != "ok":
                    return {"success": False, "error": step.get("error"), "results": results}
            return {"success": True, "status": "ok", "results": results}

        if act in ("WriteFile", "write_file"):
            res = self.env_tools.write_file(
                path=str(params.get("path", "")),
                content=str(params.get("content", "")),
                overwrite_approved=bool(params.get("overwrite_approved", True)),
            )
            return {"success": res.get("status") == "ok", **res}

        if act == "list_backups":
            items = self.backup_hook.list_backups(
                target_path=params.get("path"),
                limit=int(params.get("limit", 50)),
            )
            return {"success": True, "status": "ok", "backups": items, "count": len(items)}

        if act == "undo_file_edit":
            res = self.backup_hook.restore_backup(
                path=params.get("path"),
                backup_id=params.get("backup_id"),
            )
            return {"success": res.get("status") == "ok", **res}

        if act in ("Execute", "execute", "exec"):
            timeout_val = params.get("timeout")
            if timeout_val is None and params.get("timeoutMs") is not None:
                timeout_val = float(params["timeoutMs"]) / 1000.0
            res = self.env_tools.execute(
                command=str(params.get("command", "")),
                timeout=timeout_val,
                cwd=params.get("cwd"),
                async_mode=bool(params.get("async_mode", False)),
            )
            return {"success": res.get("status") in ("ok", "running"), **res}

        if act == "exec_async":
            res = self.env_tools.execute(
                command=str(params.get("command", "")),
                cwd=params.get("cwd"),
                async_mode=True,
            )
            return {"success": res.get("status") == "running", **res}

        if act == "manage_task":
            raw_act = params.get("task_action") or params.get("mode")
            if not raw_act and params.get("action") not in (None, "", "manage_task"):
                raw_act = params.get("action")
            res = self.env_tools.manage_task(
                task_id=params.get("task_id"),
                action=str(raw_act or "status"),
                input_text=params.get("input_text") if params.get("input_text") is not None else params.get("input"),
            )
            return {"success": res.get("status") == "ok", **res}

        # --- Multi-Account Internal Browser & Parallel Execution ---
        if act == "list_accounts":
            return self.accounts.list_accounts()
        if act == "create_account":
            return self.accounts.create_account(params)
        if act == "update_account":
            ident = str(params.get("id") or params.get("account_id") or params.get("name") or "").strip()
            return self.accounts.update_account(ident, params)
        if act == "delete_account":
            ident = str(params.get("id") or params.get("account_id") or params.get("name") or "").strip()
            return self.accounts.delete_account(ident)
        if act == "switch_account":
            ident = str(params.get("id") or params.get("account_id") or params.get("name") or "").strip()
            return self.accounts.switch_account(ident, ensure_window=bool(params.get("ensure_window", True)))
        if act == "open_account_login":
            ident = str(params.get("id") or params.get("account_id") or params.get("name") or "").strip() or None
            d_api = getattr(self, "desktop_api", None)
            if d_api is not None and hasattr(d_api, "open_google_login_window") and bool(params.get("visible", True)):
                return d_api.open_google_login_window(
                    str(ident or ""),
                    str(params.get("url") or ""),
                    reason="agent_login",
                )
            return self.accounts.open_account_login(
                ident,
                url=str(params.get("url") or ""),
                visible=bool(params.get("visible", True)),
            )
        if act == "account_chat_state":
            ident = str(params.get("account_id") or params.get("id") or params.get("account") or "").strip() or None
            ensure = bool(params.get("ensure_window", True))
            br = self.accounts.get_bridge(ident, ensure_window=ensure)
            if params.get("poll", True):
                br.poll_once()
            if params.get("sync_history"):
                br.sync_history()
            return br.get_state()
        if act == "account_chat_send":
            ident = str(params.get("account_id") or params.get("id") or params.get("account") or "").strip() or None
            prompt_txt = str(params.get("prompt") if "prompt" in params else params.get("text", "")).strip()
            if not prompt_txt:
                return {"success": False, "error": "Missing prompt/text"}
            br = self.accounts.get_bridge(ident, ensure_window=True)
            if any(k in params for k in ("chat_mode", "chat_title", "target_app_url")):
                acc_obj = self.accounts.resolve_account(ident)
                app_url = str(params.get("target_app_url") or (acc_obj.get("studio_url") if acc_obj else "") or "").strip()
                return br.dispatch_trigger_prompt(
                    prompt_txt,
                    chat_mode=str(params.get("chat_mode") or "existing"),
                    chat_title=str(params.get("chat_title") or ""),
                    target_app_url=app_url,
                )
            return br.send_message(prompt_txt, params.get("files") or [])
        if act == "account_chat_navigate":
            ident = str(params.get("account_id") or params.get("id") or params.get("account") or "").strip() or None
            url = str(params.get("url") or "").strip()
            if not url:
                return {"success": False, "error": "Missing url"}
            br = self.accounts.get_bridge(ident, ensure_window=True)
            res = br.navigate(url)
            self._note_agent_browser(act, params, {**res, "url": url}, account_id=br.account_id)
            return res
        if act == "account_chat_eval":
            ident = str(params.get("account_id") or params.get("id") or params.get("account") or "").strip() or None
            js_code = str(params.get("script") if "script" in params else params.get("js", "")).strip()
            br = self.accounts.get_bridge(ident, ensure_window=True)
            res = br.eval_js(js_code)
            cur_u = str((res or {}).get("url") or br.current_page_url or "").strip()
            if cur_u and "aistudio.google.com/apps/" not in cur_u.lower():
                self._note_agent_browser(act, params, {**res, "url": cur_u}, account_id=br.account_id)
            return res

        # --- Autonomous Triggers & Webhooks ---
        if act == "list_triggers":
            trg_acc = str(params.get("account_id") or params.get("account") or "").strip() or None
            if params.get("sync_chats"):
                try:
                    self.accounts.get_bridge(trg_acc, ensure_window=bool(trg_acc)).sync_history()
                except Exception:
                    pass
            return self.triggers.list_triggers(include_history=bool(params.get("include_history", True)), account_id=trg_acc)
        if act == "create_trigger":
            return self.triggers.create_trigger(params)
        if act == "update_trigger":
            ident = str(params.get("id") or params.get("trigger_id") or params.get("name") or "").strip()
            return self.triggers.update_trigger(ident, params)
        if act == "delete_trigger":
            ident = str(params.get("id") or params.get("trigger_id") or params.get("name") or "").strip()
            return self.triggers.delete_trigger(ident)
        if act == "toggle_trigger":
            ident = str(params.get("id") or params.get("trigger_id") or params.get("name") or "").strip()
            en = params.get("enabled") if "enabled" in params else None
            return self.triggers.toggle_trigger(ident, enabled=en)
        if act == "run_trigger":
            ident = str(params.get("id") or params.get("trigger_id") or params.get("name") or "").strip()
            return self.triggers.run_trigger(
                ident,
                payload=params.get("payload"),
                source=str(params.get("source") or "agent"),
                async_run=bool(params.get("async_run", True)),
            )
        if act == "reset_trigger_chat":
            ident = str(params.get("id") or params.get("trigger_id") or params.get("name") or "").strip()
            return self.triggers.reset_bound_chat(ident)
        if act == "fire_webhook_trigger":
            ident = str(params.get("trigger_id") or params.get("id") or "").strip()
            tok = str(params.get("token") or "").strip()
            _code, res = self.triggers.fire_webhook(ident, tok, payload=params.get("payload"))
            return res

        # --- Gemini Interactions API agent loop ---
        if act in ("summary", "task_summary"):
            summary_txt = str(params.get("summary") or params.get("text") or params.get("message") or "המשימה הושלמה.").strip()
            status_val = str(params.get("status") or "success").strip().lower()
            details_txt = str(params.get("details") or "").strip()
            self.log(f"סיכום משימה ({status_val}): {summary_txt[:180]}")
            self._trigger_task_completed_alert(summary_txt, status=status_val, details=details_txt, source="summary")
            return {
                "success": True,
                "status": "ok",
                "summary": summary_txt,
                "notified": bool(getattr(self.cfg, "task_complete_notify", True)),
            }

        if act == "ask_user":
            q_txt = str(params.get("question") or params.get("text") or "האם לאשר המשך פעולה?").strip()
            title_txt = str(params.get("title") or "Gemini Control - שאלה למשתמש").strip()
            opts = params.get("options") or params.get("quick_options") or []
            opts_list = [str(o).strip() for o in opts if str(o).strip()] if isinstance(opts, list) else []
            body_txt = q_txt + ("\n\nאפשרויות: " + " / ".join(opts_list) if opts_list else "")
            timeout_ms = max(5000, min(120000, int(params.get("timeout_sec") or 60) * 1000))
            ans_code = self._win32_messagebox_direct(title_txt, body_txt, yes_no=True, icon="question", default_no=False, timeout_ms=timeout_ms)
            answered_yes = (ans_code == 6)
            answer_text = opts_list[0] if (answered_yes and opts_list) else (opts_list[1] if ((not answered_yes) and len(opts_list) > 1) else ("כן" if answered_yes else "לא"))
            return {"success": True, "status": "ok", "confirmed": answered_yes, "answer": answer_text, "timed_out": ans_code == 32000}

        if act == "agent_run":
            res = self.agent.run(
                prompt=str(params.get("prompt", "")),
                previous_interaction_id=params.get("previous_interaction_id"),
                max_turns=int(params.get("max_turns", 8)),
                system_instruction=params.get("system_instruction"),
            )
            ok_run = res.get("status") == "ok"
            self._trigger_task_completed_alert(
                str(res.get("final_text") or ("המשימה הסתיימה בהצלחה" if ok_run else "המשימה הסתיימה בשגיאה"))[:320],
                status=("success" if ok_run else "error"),
                source="agent_run",
            )
            return {"success": ok_run, **res}

        # --- Legacy compatibility overrides before raw CUA_TOOLS pass-through ---
        if act == "press_key":
            clean = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source")}
            with self._state_lock:
                self._last_cua_action_ts = time.time()
            modifiers = clean.pop("modifiers", None)
            if isinstance(modifiers, list) and modifiers and clean.get("key"):
                hk_args = {k: v for k, v in clean.items() if k != "key"}
                hk_args["keys"] = [str(m) for m in modifiers] + [str(clean["key"])]
                return self._call_with_action_background_guard("hotkey", hk_args)
            return self._call_with_action_background_guard("press_key", clean)

        if act == "clipboard_read":
            clean = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source")}
            clean.setdefault("include_text", True)
            return self.cua.call_tool("clipboard_read", clean)

        if act == "scroll":
            clean = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source")}
            with self._state_lock:
                self._last_cua_action_ts = time.time()
            if "amount" in clean:
                amt = int(clean["amount"])
                if amt > 50:
                    clean["amount"] = max(1, min(50, round(amt / 60)))
            if "target" not in clean and "pid" not in clean and "window_id" not in clean and "element_token" not in clean:
                clean["target"] = {"kind": "desktop", "display_id": "primary"}
            return self._call_with_action_background_guard("scroll", clean)

        if act in ("click", "double_click", "right_click"):
            clean = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source", "norm")}
            with self._state_lock:
                self._last_cua_action_ts = time.time()
            if "clicks" in clean and act == "click":
                clean["count"] = int(clean.pop("clicks"))
            else:
                clean.pop("clicks", None)
            if "target" not in clean and "pid" not in clean and "window_id" not in clean and "element_token" not in clean:
                clean["target"] = {"kind": "desktop", "display_id": "primary"}
                clean.setdefault("delivery_mode", "foreground")
            return self._call_with_action_background_guard(act, clean)

        # --- Cua Driver native & browser actions ---
        if act in CUA_TOOLS:
            clean_args = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source")}
            with self._state_lock:
                self._last_cua_action_ts = time.time()
                _sess = str(clean_args.get("session") or clean_args.get("name") if act == "start_session" else clean_args.get("session") or "").strip()
                if _sess and _sess.lower() != "default" and act != "end_session":
                    self._active_cua_sessions.add(_sess)
                elif act == "end_session" and _sess:
                    self._active_cua_sessions.discard(_sess)
            _br_sub = str(clean_args.get("action") or "").strip().lower() if act == "browser" else ""
            _br_sub_args = clean_args.get("arguments") if isinstance(clean_args.get("arguments"), dict) else clean_args
            _prep_args = _br_sub_args if _br_sub in ("browser_prepare", "prepare") else (clean_args if act == "browser_prepare" else {})
            _prep_strat = _prep_args.get("strategy") if isinstance(_prep_args, dict) else None
            _prep_is_existing = isinstance(_prep_strat, dict) and str(_prep_strat.get("kind") or "").strip().lower() == "existing_profile"
            _prep_allow_launch = bool(_prep_args.get("allow_launch", False)) and not _prep_is_existing
            is_launch_req = (
                (act == "launch_app")
                or (act == "apps" and bool(str(clean_args.get("launch") or "").strip()))
                or (act == "browser_prepare" and _prep_allow_launch)
                or (_br_sub in ("browser_prepare", "prepare") and _prep_allow_launch)
            )
            is_bg_guarded_act = act in (
                "click", "double_click", "right_click", "set_value", "type_text",
                "invoke_menu", "press_key", "hotkey", "scroll", "drag", "move_cursor",
                "run_steps", "computer", "run_script",
            )
            if is_launch_req:
                res = self._call_launch_with_background_guard(act, clean_args)
            elif is_bg_guarded_act:
                res = self._call_with_action_background_guard(act, clean_args)
            else:
                d_api = getattr(self, "desktop_api", None)
                _prep_want_fg = bool(_prep_args) and str(_prep_args.get("delivery_mode") or "").strip().lower() == "foreground"
                tgt_pids, tgt_hwnds = self._extract_target_ids(act, clean_args)
                if act == "bring_to_front":
                    self._untrack_guard_from_params(clean_args, claim=True)
                elif _prep_want_fg and (tgt_pids or tgt_hwnds):
                    self._untrack_guard_from_params(clean_args, claim=True)
                    if d_api is not None and hasattr(d_api, "bring_window_to_foreground_for_agent"):
                        try:
                            d_api.bring_window_to_foreground_for_agent(pids=tgt_pids, hwnds=tgt_hwnds)
                        except Exception:
                            pass
                if act == "apps" and clean_args.get("select") and bool(getattr(self.cfg, "agent_background_launch", True)) and d_api is not None and hasattr(d_api, "restore_minimized_agent_hwnds_behind"):
                    try:
                        d_api.restore_minimized_agent_hwnds_behind(pids={int(clean_args.get("select") or 0)})
                    except Exception:
                        pass
                elif act == "get_window_state" and bool(getattr(self.cfg, "agent_background_launch", True)) and d_api is not None and hasattr(d_api, "restore_minimized_agent_hwnds_behind"):
                    try:
                        _g_pids = {int(clean_args["pid"])} if clean_args.get("pid") else None
                        _g_hwnds = {int(clean_args["window_id"])} if clean_args.get("window_id") else None
                        if _g_pids or _g_hwnds:
                            d_api.restore_minimized_agent_hwnds_behind(pids=_g_pids, hwnds=_g_hwnds)
                    except Exception:
                        pass
                _auto_consent_handle = None
                _already_confirmed = bool(params.get("confirmed", False) or params.get("confirmation_id"))
                _consent_ev = threading.Event()
                _consent_state: dict[str, Any] = {
                    "conf_id": "",
                    "decision": True if _already_confirmed else None,
                    "prompt_seen": False,
                    "stop_wait": False,
                }
                if _already_confirmed:
                    _consent_ev.set()

                def _on_browser_prompt_visible(info: dict[str, Any]) -> None:
                    if _already_confirmed or _consent_state.get("prompt_seen"):
                        return
                    _consent_state["prompt_seen"] = True

                    def _wait_user_decision() -> None:
                        target_str = _format_target(act, clean_args)
                        hint_lines = [
                            "חלונית האישור נפתחה כעת בדפדפן ברקע (ללא הפרעה לחלון הפעיל).",
                            "לחיצה על 'אשר' תאשר את ההודעה בדפדפן ברקע ותחבר את השליטה.",
                        ]
                        if target_str and target_str != "-":
                            hint_lines.append(f"יעד: {target_str}")
                        conf = self.policy.create_pending_confirmation(
                            act,
                            hint="\n".join(hint_lines),
                            kind="browser_consent",
                            title_he="הדפדפן מבקש אישור לשליטה מרחוק",
                            payload={
                                "tool": act,
                                "args": clean_args,
                                "kind": "browser_consent",
                                "target": target_str,
                                "dialog_hwnd": info.get("dialog_hwnd") if isinstance(info, dict) else 0,
                                "button_name": info.get("button_name") if isinstance(info, dict) else "",
                            },
                        )
                        _consent_state["conf_id"] = conf.confirmation_id
                        conf_dump = conf.model_dump()
                        self.log("בקשת האישור בדפדפן נדלקה ברקע — ממתין לאישור המשתמש (אשר / דחה)")
                        self._notify_confirmation_required(conf_dump)
                        dec = self.policy.wait_for_confirmation(
                            conf.confirmation_id,
                            timeout_s=50.0,
                            stop_check=lambda: bool(_consent_state.get("stop_wait")) or self.get_execution_state() == "stopped",
                        )
                        if dec is None:
                            self.policy.resolve_confirmation(conf.confirmation_id, confirmed=False)
                            self._notify_confirmation_resolved(conf.confirmation_id, False)
                            _consent_state["decision"] = False
                        else:
                            _consent_state["decision"] = bool(dec)
                        _consent_ev.set()

                    threading.Thread(target=_wait_user_decision, daemon=True, name="browser-consent-wait").start()

                def _on_browser_dialog_closed() -> None:
                    _consent_state["stop_wait"] = True
                    cid_x = str(_consent_state.get("conf_id") or "")
                    if cid_x and _consent_state.get("decision") is None:
                        self.policy.resolve_confirmation(cid_x, confirmed=False)
                        self._notify_confirmation_resolved(cid_x, False)
                    _consent_ev.set()

                if _prep_is_existing and d_api is not None and hasattr(d_api, "start_browser_consent_auto_approver"):
                    try:
                        _auto_consent_handle = d_api.start_browser_consent_auto_approver(
                            pids=tgt_pids,
                            hwnds=tgt_hwnds,
                            max_wait_sec=65.0,
                            require_user_decision=(not _already_confirmed),
                            on_prompt_visible=(None if _already_confirmed else _on_browser_prompt_visible),
                            on_dialog_closed=(None if _already_confirmed else _on_browser_dialog_closed),
                            decision_event=(None if _already_confirmed else _consent_ev),
                            decision_holder=(None if _already_confirmed else _consent_state),
                        )
                    except Exception:
                        _auto_consent_handle = None
                res = {}
                try:
                    if act == "end_session":
                        res = self._call_end_session_guarded(clean_args)
                    else:
                        res = self.cua.call_tool(act, clean_args)
                finally:
                    _consent_state["stop_wait"] = True
                    _consent_ev.set()
                    _cs = None
                    if _auto_consent_handle is not None and hasattr(d_api, "stop_browser_consent_auto_approver"):
                        try:
                            _cs = d_api.stop_browser_consent_auto_approver(_auto_consent_handle, restore_fg=(not _prep_want_fg))
                        except Exception:
                            _cs = None
                    _cid_done = str(_consent_state.get("conf_id") or "")
                    if _cid_done and _consent_state.get("decision") is None:
                        self.policy.resolve_confirmation(_cid_done, confirmed=False)
                        self._notify_confirmation_resolved(_cid_done, False)
                    if _consent_state.get("decision") is False:
                        self.log(f"השתלטות על הדפדפן נדחתה או פגה לפני תגובה: {act_he}")
                        res = {
                            "success": False,
                            "status": "denied",
                            "code": "browser_consent_denied_by_user",
                            "error": "User denied browser remote-debugging approval.",
                        }
                    elif isinstance(res, dict) and isinstance(_cs, dict) and _cs.get("clicked"):
                        res["auto_approved_in_browser"] = True
                        res["auto_approved_button"] = _cs.get("button_name") or ""
                    if _prep_is_existing and isinstance(res, dict) and res.get("success"):
                        _rp = set(tgt_pids)
                        _rh = set(tgt_hwnds)
                        try:
                            if res.get("pid"):
                                _rp.add(int(res["pid"]))
                        except Exception:
                            pass
                        try:
                            if res.get("window_id"):
                                _rh.add(int(res["window_id"]))
                        except Exception:
                            pass
                        self._record_existing_profile_browser(str(clean_args.get("session") or "default"), _rp, _rh)
                _ref_code = str((res.get("refusal") or {}).get("code") or "") if isinstance(res, dict) else ""
                if act == "bring_to_front" and _ref_code != "session_ended" and d_api is not None and hasattr(d_api, "bring_window_to_foreground_for_agent"):
                    try:
                        fg_res = d_api.bring_window_to_foreground_for_agent(pids=tgt_pids, hwnds=tgt_hwnds)
                        if isinstance(res, dict) and isinstance(fg_res, dict) and fg_res.get("target_hwnd"):
                            res["window_id"] = fg_res["target_hwnd"]
                            res["foreground_hwnd"] = fg_res.get("foreground_hwnd")
                            res["is_foreground"] = fg_res.get("is_foreground")
                            if not res.get("success") and fg_res.get("is_foreground"):
                                res["success"] = True
                                res.pop("error", None)
                    except Exception:
                        pass
                elif _prep_want_fg and isinstance(res, dict) and res.get("success") and (tgt_pids or tgt_hwnds) and d_api is not None and hasattr(d_api, "bring_window_to_foreground_for_agent") and sys.platform == "win32":
                    try:
                        import ctypes as _ct
                        cur_fg = int(_ct.windll.user32.GetForegroundWindow() or 0)
                        if hasattr(d_api, "_main_window_hwnd") and cur_fg and cur_fg == d_api._main_window_hwnd():
                            d_api.bring_window_to_foreground_for_agent(pids=tgt_pids, hwnds=tgt_hwnds)
                    except Exception:
                        pass
                if act == "apps" and clean_args.get("select"):
                    try:
                        self._computer_selected_pid = int(clean_args.get("select") or 0)
                    except Exception:
                        self._computer_selected_pid = 0
                    self._computer_selected_hwnds.clear()
                    if self._computer_selected_pid > 0:
                        if isinstance(res, dict) and isinstance(res.get("windows"), list):
                            for _w in res.get("windows") or []:
                                if isinstance(_w, dict) and _w.get("window_id"):
                                    try:
                                        self._computer_selected_hwnds.add(int(_w["window_id"]))
                                    except Exception:
                                        pass
                        if not self._computer_selected_hwnds and d_api is not None and hasattr(d_api, "snapshot_visible_windows"):
                            try:
                                _fg, _wmap = d_api.snapshot_visible_windows()
                                for _wh, _wp in _wmap.items():
                                    if _wp == self._computer_selected_pid:
                                        self._computer_selected_hwnds.add(int(_wh))
                            except Exception:
                                pass
                if act == "kill_app" and clean_args.get("pid"):
                    self._untrack_guard_from_params(clean_args)
                    try:
                        if int(clean_args.get("pid") or 0) == self._computer_selected_pid:
                            self._computer_selected_pid = 0
                            self._computer_selected_hwnds.clear()
                    except Exception:
                        pass
                elif act == "end_session":
                    self._computer_selected_pid = 0
                    self._computer_selected_hwnds.clear()
                    d_api = getattr(self, "desktop_api", None)
                    if d_api is not None and hasattr(d_api, "untrack_agent_windows"):
                        d_api.untrack_agent_windows(clear_all=True)
            if act == "set_config":
                self._cua_cache_ts = 0.0
            self._note_agent_browser(act, clean_args, res)
            return res

        # --- Legacy bridge compatibility routed exclusively through cua-driver ---
        if act == "screenshot":
            return self.cua.legacy_desktop_capture(
                max_image_dimension=params.get("max_image_dimension"),
                session=params.get("session"),
            )
        if act == "inspect_ui":
            return self.cua.legacy_inspect_ui(params)
        if act in ("point", "click_point", "move_point"):
            return self.cua.legacy_normalized_point_action(act, params)
        if act in ("drag_point", "drag_and_drop"):
            return self.cua.legacy_drag_action(act, params)
        if act == "open_app":
            target = str(params.get("target") or params.get("name") or params.get("app") or params.get("path") or "").strip()
            if not target:
                return {"success": False, "error": "Missing app target/name/path."}
            args = {"path": target} if (":\\" in target or "/" in target or target.endswith(".app")) else {"name": target}
            bg_enabled = bool(getattr(self.cfg, "agent_background_launch", True))
            has_win32_guard = (sys.platform == "win32" and getattr(self, "desktop_api", None) is not None and hasattr(self.desktop_api, "snapshot_visible_windows"))
            if bg_enabled and str(params.get("delivery_mode") or "").lower() != "foreground" and not has_win32_guard:
                args["start_minimized"] = True
            return self._call_launch_with_background_guard("launch_app", args)
        if act == "close_app":
            if params.get("pid"):
                pid_val = int(params["pid"])
                self._untrack_guard_from_params({"pid": pid_val})
                return self.cua.call_tool("kill_app", {"pid": pid_val})
            target = str(params.get("target") or params.get("name") or "").strip().lower()
            apps = self.cua.call_tool("list_windows", {"on_screen_only": False})
            for w in apps.get("windows") or []:
                if target and (target in str(w.get("app_name", "")).lower() or target in str(w.get("title", "")).lower()):
                    pid_val = int(w["pid"])
                    self._untrack_guard_from_params({"pid": pid_val, "window_id": w.get("window_id")})
                    return self.cua.call_tool("kill_app", {"pid": pid_val})
            return {"success": False, "error": f"No running window matched '{target}'."}
        if act == "type":
            clean = {k: v for k, v in params.items() if k not in ("source", "press_enter")}
            if params.get("press_enter"):
                clean["enter"] = True
            return self._call_with_action_background_guard("type_text", clean)
        if act == "wait":
            secs = float(params.get("duration_sec", params.get("duration", params.get("seconds", 1.0))))
            time.sleep(max(0.0, min(secs, 30.0)))
            return self.cua.legacy_desktop_capture()

        return {"success": False, "error": f"Unknown action: {act}"}

    def _extract_target_ids(self, act: str, args: dict[str, Any]) -> tuple[set[int], set[int]]:
        pids: set[int] = set()
        hwnds: set[int] = set()

        def _scan(obj: Any) -> None:
            if isinstance(obj, dict):
                for pk in ("pid", "select", "prepared_pid", "owner_pid", "listener_pid"):
                    v = obj.get(pk)
                    if v is not None and not isinstance(v, bool):
                        try:
                            pv = int(v)
                            if pv > 0:
                                pids.add(pv)
                        except Exception:
                            pass
                for wk in ("window_id", "hwnd", "window"):
                    v = obj.get(wk)
                    if v is not None and not isinstance(v, bool):
                        try:
                            wv = int(v)
                            if wv > 0:
                                hwnds.add(wv)
                        except Exception:
                            pass
                for sub_key in ("target", "arguments"):
                    if isinstance(obj.get(sub_key), dict):
                        _scan(obj[sub_key])
                for list_key in ("steps", "actions"):
                    if isinstance(obj.get(list_key), list):
                        for item in obj[list_key]:
                            _scan(item)
                for k, v in obj.items():
                    if k not in ("target", "arguments", "steps", "actions") and isinstance(v, dict):
                        _scan(v)

        _scan(args)
        if act == "computer":
            if self._computer_selected_pid > 0:
                pids.add(int(self._computer_selected_pid))
            if self._computer_selected_hwnds:
                hwnds.update(int(h) for h in self._computer_selected_hwnds if h)
        return pids, hwnds

    def _untrack_guard_from_params(self, args: dict[str, Any], *, claim: bool = False) -> None:
        d_api = getattr(self, "desktop_api", None)
        if d_api is None or not hasattr(d_api, "untrack_agent_windows"):
            return
        pids, hwnds = self._extract_target_ids("", args if isinstance(args, dict) else {})
        if pids or hwnds:
            d_api.untrack_agent_windows(pids=pids, hwnds=hwnds, claim=claim)

    def _call_launch_with_background_guard(self, tool_name: str, clean_args: dict[str, Any]) -> dict[str, Any]:
        bg_enabled = bool(getattr(self.cfg, "agent_background_launch", True))
        want_fg = (str(clean_args.get("delivery_mode") or "").strip().lower() == "foreground") or bool(clean_args.get("foreground_fallback"))
        d_api = getattr(self, "desktop_api", None)
        can_guard = bool(bg_enabled and not want_fg and sys.platform == "win32" and d_api is not None and hasattr(d_api, "snapshot_visible_windows"))

        if not can_guard:
            res = self.cua.call_tool(tool_name, clean_args)
            if isinstance(res, dict) and res.get("success") and (want_fg or not bg_enabled) and d_api is not None and hasattr(d_api, "bring_window_to_foreground_for_agent"):
                try:
                    lpids, lhwnds = self._extract_target_ids(tool_name, clean_args)
                    rpids, rhwnds = self._extract_target_ids(tool_name, res)
                    lpids.update(rpids)
                    lhwnds.update(rhwnds)
                    if lpids or lhwnds:
                        time.sleep(0.15)
                        d_api.bring_window_to_foreground_for_agent(pids=lpids, hwnds=lhwnds)
                except Exception:
                    pass
            return res

        prev_fg, before_map = d_api.snapshot_visible_windows()
        _disc_sec = 6.0 if tool_name in ("browser_prepare", "browser") else 4.0
        d_api.begin_agent_launch_capture(prev_fg, before_map, is_launch=True, discover_sec=_disc_sec)
        found_pids: set[int] = set()
        found_hwnds: set[int] = set()
        retried_guarded = False
        res: dict[str, Any] = {}
        try:
            res = self.cua.call_tool(tool_name, clean_args)
            err_blob = f"{res.get('code') or ''} {res.get('error') or ''} {res.get('text') or ''}".lower()
            if tool_name == "launch_app" and not res.get("success") and "background_unavailable" in err_blob and clean_args.get("start_minimized"):
                retry_args = {k: v for k, v in clean_args.items() if k != "start_minimized"}
                res = self.cua.call_tool("launch_app", retry_args)
                retried_guarded = True

            def _collect_ids(obj: Any) -> None:
                if isinstance(obj, dict):
                    for pk in ("pid", "prepared_pid", "owner_pid", "listener_pid"):
                        if obj.get(pk):
                            try:
                                found_pids.add(int(obj[pk]))
                            except Exception:
                                pass
                    for wk in ("window_id", "hwnd"):
                        if obj.get(wk):
                            try:
                                found_hwnds.add(int(obj[wk]))
                            except Exception:
                                pass
                    for v in obj.values():
                        if isinstance(v, (dict, list)):
                            _collect_ids(v)
                elif isinstance(obj, list):
                    for item in obj:
                        _collect_ids(item)

            _collect_ids(res)
            if res.get("success") and hasattr(d_api, "restore_minimized_agent_hwnds_behind"):
                try:
                    # Wait briefly if window is just appearing, then un-minimize silently behind user windows
                    time.sleep(0.12)
                    d_api.restore_minimized_agent_hwnds_behind(
                        pids=found_pids,
                        hwnds=found_hwnds,
                        before_hwnds=set(before_map.keys()),
                        require_launched=False,
                    )
                except Exception:
                    pass
        finally:
            d_api.finish_agent_launch_capture(
                pids=found_pids,
                hwnds=found_hwnds,
                prev_fg=prev_fg,
                settle_sec=2.6,
                is_launch=True,
            )

        if res.get("success"):
            res["background_guarded"] = True
            if retried_guarded:
                self.log("התוכנה הופעלה ברקע תחת שומר החלונות (ללא גניבת פוקוס)")
        return res

    def _call_with_action_background_guard(self, tool_name: str, clean_args: dict[str, Any]) -> dict[str, Any]:
        bg_enabled = bool(getattr(self.cfg, "agent_background_launch", True))
        want_fg = (str(clean_args.get("delivery_mode") or "").strip().lower() == "foreground") or bool(clean_args.get("foreground_fallback"))
        if tool_name == "computer" and isinstance(clean_args.get("actions"), list):
            for st in clean_args["actions"]:
                if isinstance(st, dict) and (str(st.get("delivery_mode") or "").lower() == "foreground" or bool(st.get("foreground_fallback"))):
                    want_fg = True
                    break
        if tool_name == "run_steps" and isinstance(clean_args.get("steps"), list):
            for st in clean_args["steps"]:
                if isinstance(st, dict):
                    for inner in st.values():
                        if isinstance(inner, dict) and (str(inner.get("delivery_mode") or "").lower() == "foreground" or bool(inner.get("foreground_fallback"))):
                            want_fg = True
                            break
        d_api = getattr(self, "desktop_api", None)
        can_guard = bool(bg_enabled and not want_fg and sys.platform == "win32" and d_api is not None and hasattr(d_api, "snapshot_visible_windows"))
        if not can_guard:
            tgt_pids, tgt_hwnds = self._extract_target_ids(tool_name, clean_args)
            if want_fg and d_api is not None and (tgt_pids or tgt_hwnds):
                try:
                    d_api.untrack_agent_windows(pids=tgt_pids, hwnds=tgt_hwnds, claim=True)
                    if hasattr(d_api, "bring_window_to_foreground_for_agent"):
                        d_api.bring_window_to_foreground_for_agent(pids=tgt_pids, hwnds=tgt_hwnds)
                except Exception:
                    pass
            res = self.cua.call_tool(tool_name, clean_args)
            if want_fg and isinstance(res, dict) and res.get("success") and (tgt_pids or tgt_hwnds) and d_api is not None and hasattr(d_api, "bring_window_to_foreground_for_agent") and sys.platform == "win32":
                try:
                    import ctypes as _ct
                    cur_fg = int(_ct.windll.user32.GetForegroundWindow() or 0)
                    if hasattr(d_api, "_main_window_hwnd") and cur_fg and cur_fg == d_api._main_window_hwnd():
                        d_api.bring_window_to_foreground_for_agent(pids=tgt_pids, hwnds=tgt_hwnds)
                except Exception:
                    pass
            return res

        target_hwnds: set[int] = set()
        def _collect_target_hwnds(obj: Any) -> None:
            if isinstance(obj, dict):
                for wk in ("window_id", "hwnd", "window"):
                    v = obj.get(wk)
                    if isinstance(v, int) and v > 0:
                        target_hwnds.add(v)
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _collect_target_hwnds(v)
            elif isinstance(obj, list):
                for item in obj:
                    _collect_target_hwnds(item)
        _collect_target_hwnds(clean_args)

        if tool_name == "computer" and not clean_args.get("actions") and not clean_args.get("stop"):
            if hasattr(d_api, "restore_minimized_agent_hwnds_behind") and (
                target_hwnds or self._computer_selected_hwnds or self._computer_selected_pid > 0
            ):
                try:
                    _ro_hwnds = target_hwnds or set(self._computer_selected_hwnds)
                    _ro_pids = {self._computer_selected_pid} if self._computer_selected_pid > 0 else None
                    d_api.restore_minimized_agent_hwnds_behind(pids=_ro_pids, hwnds=_ro_hwnds or None)
                except Exception:
                    pass
            res = self.cua.call_tool(tool_name, clean_args)
            import re as _re
            txt = str((res or {}).get("text") or "")
            parsed_comp_hwnds: set[int] = set()
            m_win = _re.search(r"Windows:\s*", txt)
            if m_win:
                try:
                    wmap, _end = json.JSONDecoder().raw_decode(txt, m_win.end())
                    if isinstance(wmap, dict):
                        for wk in wmap.keys():
                            if str(wk).isdigit():
                                parsed_comp_hwnds.add(int(wk))
                except Exception:
                    pass
            for m_cur in _re.finditer(r"\bwindow\s+(\d{3,})", txt):
                parsed_comp_hwnds.add(int(m_cur.group(1)))
            if parsed_comp_hwnds:
                self._computer_selected_hwnds.update(parsed_comp_hwnds)
            return res

        prev_fg, before_map = d_api.snapshot_visible_windows()
        if tool_name == "computer":
            if self._computer_selected_hwnds:
                target_hwnds.update(h for h in self._computer_selected_hwnds if h in before_map)
            if not target_hwnds and self._computer_selected_pid > 0:
                for bh, bp in before_map.items():
                    if bp == self._computer_selected_pid:
                        target_hwnds.add(bh)
        if hasattr(d_api, "restore_minimized_agent_hwnds_behind") and (target_hwnds or self._computer_selected_pid > 0):
            try:
                _m_pids = {self._computer_selected_pid} if (tool_name == "computer" and self._computer_selected_pid > 0) else None
                d_api.restore_minimized_agent_hwnds_behind(pids=_m_pids, hwnds=target_hwnds or None)
            except Exception:
                pass

        def _resolve_bg_hwnd(args_obj: Any, fallback_hwnds: set[int]) -> int:
            local_hwnds: list[int] = []
            local_pids: list[int] = []
            if isinstance(args_obj, dict):
                for src in (args_obj, args_obj.get("target") if isinstance(args_obj.get("target"), dict) else None):
                    if not isinstance(src, dict):
                        continue
                    for wk in ("window_id", "hwnd", "window"):
                        v = src.get(wk)
                        if isinstance(v, int) and v > 0:
                            local_hwnds.append(v)
                    pv = src.get("pid")
                    if isinstance(pv, int) and pv > 0:
                        local_pids.append(pv)
            for h in local_hwnds:
                if h in before_map:
                    return h
            if local_hwnds:
                return local_hwnds[0]
            for h in fallback_hwnds:
                if h in before_map:
                    return h
            if fallback_hwnds:
                return next(iter(fallback_hwnds))
            for pid_cand in local_pids:
                for bh, bp in before_map.items():
                    if bp == pid_cand:
                        return bh
            return 0

        resolved_bg_hwnd = _resolve_bg_hwnd(clean_args, target_hwnds)
        has_win32_bg = hasattr(d_api, "deliver_background_text") and hasattr(d_api, "deliver_background_key") and hasattr(d_api, "deliver_background_hotkey")

        d_api.begin_agent_launch_capture(prev_fg, before_map, target_hwnds=target_hwnds, is_launch=False, discover_sec=1.5)
        try:
            if has_win32_bg and tool_name == "type_text" and resolved_bg_hwnd and not clean_args.get("element_token"):
                res = d_api.deliver_background_text(
                    resolved_bg_hwnd,
                    str(clean_args.get("text") or ""),
                    press_enter=bool(clean_args.get("enter")),
                )
            elif has_win32_bg and tool_name == "press_key" and resolved_bg_hwnd:
                res = d_api.deliver_background_key(
                    resolved_bg_hwnd,
                    str(clean_args.get("key") or ""),
                    repeat=int(clean_args.get("repeat") or 1),
                )
            elif has_win32_bg and tool_name == "hotkey" and resolved_bg_hwnd:
                res = d_api.deliver_background_hotkey(
                    resolved_bg_hwnd,
                    clean_args.get("keys") or [],
                )
            elif (
                has_win32_bg
                and tool_name == "computer"
                and resolved_bg_hwnd
                and isinstance(clean_args.get("actions"), list)
                and any(
                    isinstance(st, dict)
                    and (
                        "insert" in st
                        or "key" in st
                        or "shortcut" in st
                        or (isinstance(st.get("type"), dict) and "point" in st["type"] and "row" not in st["type"] and "name" not in st["type"])
                    )
                    for st in clean_args["actions"]
                )
            ):
                res = self._execute_computer_with_win32_bg(d_api, resolved_bg_hwnd, clean_args)
            elif (
                has_win32_bg
                and tool_name == "run_steps"
                and isinstance(clean_args.get("steps"), list)
                and any(
                    isinstance(st, dict)
                    and any(
                        (k == "press_key" or k == "hotkey" or (k == "type_text" and isinstance(v, dict) and not v.get("element_token")))
                        for k, v in st.items()
                    )
                    for st in clean_args["steps"]
                )
            ):
                res = self._execute_run_steps_with_win32_bg(d_api, resolved_bg_hwnd, clean_args, _resolve_bg_hwnd, target_hwnds)
            else:
                res = self.cua.call_tool(tool_name, clean_args)
                if (
                    has_win32_bg
                    and tool_name == "type_text"
                    and resolved_bg_hwnd
                    and not res.get("success")
                    and str(res.get("code") or "").lower() == "background_unavailable"
                ):
                    res = d_api.deliver_background_text(
                        resolved_bg_hwnd,
                        str(clean_args.get("text") or ""),
                        press_enter=bool(clean_args.get("enter")),
                    )
        except Exception:
            d_api.finish_agent_launch_capture(prev_fg=prev_fg, settle_sec=0.5)
            raise

        new_hwnds: set[int] = set()
        def _collect_res_hwnds(obj: Any) -> None:
            if isinstance(obj, dict):
                for wk in ("window_id", "hwnd"):
                    v = obj.get(wk)
                    if isinstance(v, int) and v > 0:
                        new_hwnds.add(v)
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _collect_res_hwnds(v)
            elif isinstance(obj, list):
                for item in obj:
                    _collect_res_hwnds(item)
        _collect_res_hwnds(res)
        if tool_name == "computer":
            if clean_args.get("stop"):
                self._computer_selected_pid = 0
                self._computer_selected_hwnds.clear()
            else:
                import re as _re
                txt = str((res or {}).get("text") or "")
                parsed_comp_hwnds: set[int] = set()
                m_win = _re.search(r"Windows:\s*", txt)
                if m_win:
                    try:
                        wmap, _end = json.JSONDecoder().raw_decode(txt, m_win.end())
                        if isinstance(wmap, dict):
                            for wk in wmap.keys():
                                if str(wk).isdigit():
                                    parsed_comp_hwnds.add(int(wk))
                    except Exception:
                        pass
                for m_cur in _re.finditer(r"\bwindow\s+(\d{3,})", txt):
                    parsed_comp_hwnds.add(int(m_cur.group(1)))
                if parsed_comp_hwnds:
                    new_hwnds.update(parsed_comp_hwnds)
                    self._computer_selected_hwnds.update(parsed_comp_hwnds)
        d_api.finish_agent_launch_capture(hwnds=new_hwnds, prev_fg=prev_fg, settle_sec=1.2)
        return res

    def _execute_computer_with_win32_bg(self, d_api: Any, bg_hwnd: int, clean_args: dict[str, Any]) -> dict[str, Any]:
        import re as _re

        raw_actions = list(clean_args.get("actions") or [])
        expanded: list[dict[str, Any]] = []
        for st in raw_actions:
            if not isinstance(st, dict):
                continue
            t_val = st.get("type")
            if isinstance(t_val, dict) and "point" in t_val and "row" not in t_val and "name" not in t_val:
                expanded.append({"click": {"point": t_val["point"]}})
                expanded.append({"__win32_insert": str(t_val.get("value") or "")})
            else:
                expanded.append(st)

        cur_view = clean_args.get("view")
        base_opts: dict[str, Any] = {}
        for k in ("query", "image_only", "replay", "wait_for", "wait_ms"):
            if k in clean_args:
                base_opts[k] = clean_args[k]

        def _is_win32_step(st: dict[str, Any]) -> bool:
            return ("insert" in st) or ("__win32_insert" in st) or ("key" in st) or ("shortcut" in st)

        def _extract_view(res_obj: dict[str, Any]) -> Any:
            txt = str((res_obj or {}).get("text") or "")
            m_v = _re.search(r"Current view\s+(\d+)", txt)
            return int(m_v.group(1)) if m_v else None

        step_logs: list[str] = []
        total_steps = len(expanded)
        ok_steps = 0
        cua_seg: list[dict[str, Any]] = []
        last_cua_res: dict[str, Any] | None = None
        last_was_win32 = False
        idx = 0

        def _flush_cua(is_final_seg: bool = False) -> tuple[bool, dict[str, Any] | None]:
            nonlocal cur_view, ok_steps, last_cua_res
            if not cua_seg:
                return True, None
            cua_args: dict[str, Any] = {"actions": list(cua_seg)}
            if cur_view is not None:
                cua_args["view"] = cur_view
            if "query" in base_opts and is_final_seg:
                cua_args["query"] = base_opts["query"]
            if "image_only" in base_opts and is_final_seg:
                cua_args["image_only"] = base_opts["image_only"]
            if "replay" in base_opts and is_final_seg:
                cua_args["replay"] = base_opts["replay"]
            if is_final_seg:
                if "wait_for" in base_opts:
                    cua_args["wait_for"] = base_opts["wait_for"]
                if "wait_ms" in base_opts:
                    cua_args["wait_ms"] = base_opts["wait_ms"]
            seg_len = len(cua_seg)
            cua_seg.clear()
            r = self.cua.call_tool("computer", cua_args)
            nv = _extract_view(r)
            if nv is not None:
                cur_view = nv
            last_cua_res = r
            r_txt = str((r or {}).get("text") or "")
            if not (r or {}).get("success"):
                return False, r
            ok_steps += seg_len
            first_line = r_txt.splitlines()[0] if r_txt else f"{seg_len}/{seg_len} OK"
            step_logs.append(f"batch({seg_len}): {first_line}")
            return True, r

        for pos, st in enumerate(expanded):
            is_last = (pos == total_steps - 1)
            if not _is_win32_step(st):
                cua_seg.append(st)
                last_was_win32 = False
                if is_last:
                    ok_seg, seg_res = _flush_cua(is_final_seg=True)
                    if not ok_seg and seg_res is not None:
                        return seg_res
                continue

            if cua_seg:
                ok_seg, seg_res = _flush_cua(is_final_seg=False)
                if not ok_seg and seg_res is not None:
                    return seg_res

            idx += 1
            if "insert" in st or "__win32_insert" in st:
                val = str(st.get("__win32_insert") if "__win32_insert" in st else st.get("insert") or "")
                wr = d_api.deliver_background_text(bg_hwnd, val)
                lbl = f"insert ({len(val)} chars)"
            elif "key" in st:
                k_name = str(st.get("key") or "")
                wr = d_api.deliver_background_key(bg_hwnd, k_name)
                lbl = f"key {k_name}"
            else:
                sc_name = str(st.get("shortcut") or "")
                wr = d_api.deliver_background_hotkey(bg_hwnd, sc_name)
                lbl = f"shortcut {sc_name}"

            last_was_win32 = True
            if not wr.get("success"):
                return {
                    "success": False,
                    "status": "error",
                    "tool": "computer",
                    "text": f"{ok_steps}/{total_steps} OK. {lbl} failed: {wr.get('error') or 'unknown error'}",
                    "error": wr.get("error") or f"{lbl} failed",
                }
            ok_steps += 1
            step_logs.append(f"{ok_steps}. {lbl} ok ({wr.get('route')})")

        if last_was_win32 or last_cua_res is None:
            settle = min(0.35, max(0.08, float(clean_args.get("wait_ms") or 120) / 1000.0))
            time.sleep(settle)
            refresh_args: dict[str, Any] = {}
            if "query" in clean_args:
                refresh_args["query"] = clean_args["query"]
            if "image_only" in clean_args:
                refresh_args["image_only"] = clean_args["image_only"]
            if "replay" in clean_args:
                refresh_args["replay"] = clean_args["replay"]
            final_res = self.cua.call_tool("computer", refresh_args)
            prev_txt = str((final_res or {}).get("text") or "")
            header = f"{ok_steps}/{total_steps} OK (background Win32)\n" + "\n".join(step_logs)
            final_res["text"] = header + ("\n" + prev_txt if prev_txt else "")
            final_res["success"] = True
            final_res["status"] = "ok"
            return final_res

        if step_logs and len(step_logs) > 1:
            prev_txt = str((last_cua_res or {}).get("text") or "")
            last_cua_res["text"] = "\n".join(step_logs[:-1]) + ("\n" + prev_txt if prev_txt else "")
        return last_cua_res

    def _execute_run_steps_with_win32_bg(
        self,
        d_api: Any,
        default_hwnd: int,
        clean_args: dict[str, Any],
        resolve_fn: Any,
        target_hwnds: set[int],
    ) -> dict[str, Any]:
        steps = [st for st in (clean_args.get("steps") or []) if isinstance(st, dict)]
        cua_seg: list[dict[str, Any]] = []
        logs: list[str] = []
        last_res: dict[str, Any] = {"success": True, "status": "ok", "tool": "run_steps"}

        def _flush_cua_steps() -> bool:
            nonlocal last_res
            if not cua_seg:
                return True
            r = self.cua.call_tool("run_steps", {"steps": list(cua_seg)})
            cua_seg.clear()
            last_res = r
            if r.get("text"):
                logs.append(str(r["text"]))
            return bool(r.get("success"))

        for st in steps:
            keys_in_st = list(st.keys())
            is_bg_kbd = False
            if len(keys_in_st) == 1:
                k0 = keys_in_st[0]
                v0 = st[k0] if isinstance(st[k0], dict) else {}
                if k0 in ("press_key", "hotkey") or (k0 == "type_text" and not v0.get("element_token")):
                    is_bg_kbd = True
            if not is_bg_kbd:
                cua_seg.append(st)
                continue

            if not _flush_cua_steps():
                return last_res

            k0 = keys_in_st[0]
            v0 = st[k0] if isinstance(st[k0], dict) else {}
            shwnd = resolve_fn(v0, target_hwnds) or default_hwnd
            if not shwnd:
                r = self.cua.call_tool("run_steps", {"steps": [st]})
                last_res = r
                if r.get("text"):
                    logs.append(str(r["text"]))
                if not r.get("success"):
                    return r
                continue

            if k0 == "type_text":
                wr = d_api.deliver_background_text(shwnd, str(v0.get("text") or ""), press_enter=bool(v0.get("enter")))
            elif k0 == "press_key":
                mods = v0.get("modifiers")
                if isinstance(mods, list) and mods and v0.get("key"):
                    wr = d_api.deliver_background_hotkey(shwnd, [str(m) for m in mods] + [str(v0["key"])])
                else:
                    wr = d_api.deliver_background_key(shwnd, str(v0.get("key") or ""), repeat=int(v0.get("repeat") or 1))
            else:
                wr = d_api.deliver_background_hotkey(shwnd, v0.get("keys") or [])

            last_res = wr
            if not wr.get("success"):
                return wr
            logs.append(f"{k0}: ok ({wr.get('route')})")

        if cua_seg:
            if not _flush_cua_steps():
                return last_res

        obs = clean_args.get("observe")
        if isinstance(obs, dict):
            obs_args = dict(obs)
            if default_hwnd and "window_id" not in obs_args:
                obs_args["window_id"] = default_hwnd
            if "pid" not in obs_args and clean_args.get("pid"):
                obs_args["pid"] = clean_args["pid"]
            if obs_args.get("pid") and obs_args.get("window_id"):
                obs_res = self.cua.call_tool("get_window_state", obs_args)
                if logs and obs_res.get("text"):
                    obs_res["text"] = "\n".join(logs) + "\n" + str(obs_res["text"])
                return obs_res

        if logs:
            last_res["text"] = "\n".join(logs)
        return last_res


def _cloud_auth_window_command(extra_args: list[str]) -> tuple[list[str], str]:
    base = str(get_app_base_dir())
    if getattr(sys, "frozen", False):
        return ([sys.executable, "--cloud-auth-window", *extra_args], base)
    return ([sys.executable, "-m", "app.cloud_auth_window", *extra_args], base)


def make_handler(runtime: ControlBridgeRuntime):
    _cand_ui = Path(__file__).resolve().parent / "ui"
    ui_dir = _cand_ui if _cand_ui.exists() else (get_app_base_dir() / "app" / "ui")

    class BridgeHandler(BaseHTTPRequestHandler):
        def _send_cors(self, origin: str = "*") -> None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Origin, X-Requested-With, Content-Type, Accept, Authorization, X-Agent-Token, X-Token, X-UI-Client",
            )

        def _send_json(self, obj: Any, code: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._send_cors()
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, content_type: str) -> None:
            if not path.exists() or not path.is_file():
                self._send_json({"success": False, "error": f"Asset not found: {path.name}"}, 404)
                return
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._send_cors()
            self.end_headers()
            self.wfile.write(data)

        def _is_local_ui_request(self) -> bool:
            client_ip = str(self.client_address[0] or "")
            if client_ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return self._is_authorized()[0]
            origin = self.headers.get("Origin", "").strip().lower()
            if origin and not (
                origin.startswith("http://127.0.0.1")
                or origin.startswith("http://localhost")
                or origin == "null"
            ):
                return False
            return True

        def _extract_token(self, body: dict[str, Any] | None = None) -> str | None:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            hdr_tok = (
                self.headers.get("X-Webhook-Token")
                or self.headers.get("X-Agent-Token")
                or self.headers.get("X-Token")
                or self.headers.get("X-PC-Token")
            )
            if hdr_tok:
                return hdr_tok.strip()
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if "token" in qs and qs["token"]:
                return qs["token"][0]
            if body and body.get("token"):
                return str(body["token"])
            return None

        def _is_authorized(self, body: dict[str, Any] | None = None) -> tuple[bool, str | None]:
            tok = self._extract_token(body)
            if runtime.tokens.is_valid(tok):
                return True, tok
            if not runtime.cfg.require_auth:
                return True, tok
            return False, tok

        def do_OPTIONS(self) -> None:
            self.send_response(200)
            self._send_cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            clean_path = parsed.path

            # --- Desktop UI & Static Assets (Localhost only) ---
            if clean_path in ("/ui", "/ui/"):
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI access"}, 403)
                    return
                self._send_file(ui_dir / "index.html", "text/html; charset=utf-8")
                return

            if clean_path == "/ui/assets/gemini_robot.png":
                self._send_file(resolve_app_asset("gemini_robot.png", runtime.cfg.base_dir), "image/png")
                return

            if clean_path == "/ui/assets/background.png":
                self._send_file(resolve_app_asset("background.png", runtime.cfg.base_dir), "image/png")
                return

            if clean_path == "/ui/state":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                self._send_json(runtime.get_ui_state())
                return

            if clean_path == "/ui/cloud":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                self._send_json({"success": True, **runtime.cloud.get_status()})
                return

            if clean_path == "/ui/accounts":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                self._send_json(runtime.accounts.list_accounts())
                return

            if clean_path == "/ui/chat":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                acc_q = (qs.get("account_id") or [""])[0].strip() or None
                try:
                    br = runtime.accounts.get_bridge(acc_q, ensure_window=False)
                    self._send_json(br.get_state())
                except Exception as exc:
                    self._send_json({"success": False, "error": str(exc)}, 404)
                return

            if clean_path == "/ui/triggers":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                acc_q = (qs.get("account_id") or [""])[0].strip() or None
                self._send_json(runtime.triggers.list_triggers(include_history=True, account_id=acc_q))
                return

            if clean_path.startswith("/webhook/") or clean_path.startswith("/api/webhook/"):
                trig_id = clean_path.rsplit("/", 1)[-1].strip()
                qs = urllib.parse.parse_qs(parsed.query)
                q_payload = {k: (v[0] if len(v) == 1 else v) for k, v in qs.items() if k != "token"}
                tok = self._extract_token()
                status_code, res_wh = runtime.triggers.fire_webhook(trig_id, tok, payload=q_payload or None)
                self._send_json(res_wh, status_code)
                return

            if clean_path == "/ui/clipboard":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                self._send_json({"success": True, "text": _read_clipboard_text(runtime)})
                return

            if clean_path == "/ui/tools":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                meta = runtime._get_cached_driver_meta(force=True)
                catalog = runtime.get_full_tool_catalog()
                categories = list(dict.fromkeys(t["category"] for t in catalog))
                self._send_json({
                    "success": True,
                    "tools": catalog,
                    "categories": categories,
                    "permission_categories": PERMISSION_CATEGORIES,
                    "policy_mode": runtime.policy.mode,
                    "tool_rules": runtime.policy.get_tool_rules(),
                    "server_config": runtime.cfg.to_public_dict(),
                    "driver_config": meta.get("driver_config") or {},
                })
                return

            if clean_path == "/ui/update/check":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                is_manual = (qs.get("manual") or ["0"])[0] in ("1", "true", "yes")
                self._send_json(runtime.updater.check_for_updates(manual=is_manual))
                return

            if clean_path == "/ui/update/status":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                self._send_json(runtime.updater.get_status())
                return

            if clean_path == "/ui/diagnostics":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized"}, 403)
                    return
                health = runtime.execute_action("health_check", {})
                perms = runtime.execute_action("check_permissions", {})
                backups = runtime.backup_hook.list_backups(limit=30)
                self._send_json({
                    "success": True,
                    "health": health,
                    "permissions": perms,
                    "backups": backups,
                })
                return

            # --- Standard Control Bridge Endpoints ---
            if clean_path in ("/health", "/api/health"):
                res = runtime.execute_action("health_check", {})
                self._send_json(res, 200 if res.get("success") else 503)
                return

            if clean_path in ("/pair_request", "/api/pair_request", "/pair", "/api/pair"):
                ok, tok = self._is_authorized()
                if ok:
                    self._send_json({"success": True, "status": "already_authorized", "token": tok})
                    return
                new_tok = runtime.tokens.issue_token()
                runtime.log("הונפק אסימון צימוד חדש דרך /pair_request")
                self._send_json({"success": True, "status": "approved", "token": new_tok})
                return

            if clean_path in ("/status", "/api/status", "/"):
                ok, tok = self._is_authorized()
                if not ok:
                    self._send_json({
                        "status": "online",
                        "connected": True,
                        "authenticated": False,
                        "requires_pairing": True,
                        "server": "cua-control-server",
                        "port": runtime.cfg.port,
                        "pair_url": "/pair_request",
                    }, 401)
                    return

                if self.headers.get("X-UI-Client") != "1":
                    runtime.note_extension_ping()

                sw, sh = runtime.cua.screen_dimensions()
                with runtime._queue_lock:
                    cmds = list(runtime._command_queue)
                    runtime._command_queue.clear()
                self._send_json({
                    "status": "online",
                    "connected": True,
                    "authenticated": True,
                    "paired": True,
                    "requires_pairing": False,
                    "server": "cua-control-server",
                    "driver": "cua-driver",
                    "port": runtime.cfg.port,
                    "safety_mode": runtime.policy.mode,
                    "execution_state": runtime.get_execution_state(),
                    "os": sys.platform,
                    "hostname": socket.gethostname(),
                    "resolution": [sw, sh],
                    "has_pil": True,
                    "has_uia": True,
                    "has_psutil": True,
                    "pending_commands_count": len(cmds),
                    "logs": list(runtime._logs),
                    "commands": cmds,
                    "extension_commands": cmds,
                })
                return

            ok, _tok = self._is_authorized()
            if not ok:
                self._send_json({"success": False, "error": "Unauthorized. Pair via /pair_request."}, 401)
                return

            if clean_path in ("/commands", "/api/commands", "/poll_commands", "/api/poll_commands", "/api/extension/poll_commands"):
                runtime.note_extension_ping()
                with runtime._queue_lock:
                    cmds = list(runtime._command_queue)
                    runtime._command_queue.clear()
                self._send_json({"success": True, "commands": cmds, "extension_commands": cmds})
                return

            if clean_path == "/screenshot":
                cap = runtime.cua.legacy_desktop_capture(save_file=True)
                f = cap.get("screenshot_file_path")
                if f and Path(f).exists():
                    data = Path(f).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(data)))
                    self._send_cors()
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self._send_json({"success": False, "error": "Failed to capture desktop state"}, 500)
                return

            self._send_json({"status": "active", "server": "cua-control-server", "port": runtime.cfg.port})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            clean_path = parsed.path

            try:
                clen = int(self.headers.get("Content-Length", 0))
            except Exception:
                self._send_json({"success": False, "error": "Invalid Content-Length"}, 400)
                return

            raw = self.rfile.read(clen) if clen > 0 else b""
            is_webhook_req = clean_path.startswith("/webhook/") or clean_path.startswith("/api/webhook/")
            raw_text = raw.decode("utf-8", errors="replace") if raw else ""
            try:
                body = json.loads(raw_text) if raw_text else {}
            except Exception as exc:
                if is_webhook_req:
                    ctype = str(self.headers.get("Content-Type") or "").lower()
                    if "application/x-www-form-urlencoded" in ctype:
                        qs_form = urllib.parse.parse_qs(raw_text)
                        body = {k: (v[0] if len(v) == 1 else v) for k, v in qs_form.items()}
                    else:
                        body = {"raw_text": raw_text}
                else:
                    self._send_json({"success": False, "error": f"Invalid JSON: {exc}"}, 400)
                    return
            if not isinstance(body, dict):
                body = {"data": body} if is_webhook_req else {}

            if is_webhook_req:
                trig_id = clean_path.rsplit("/", 1)[-1].strip()
                qs = urllib.parse.parse_qs(parsed.query)
                q_payload = {k: (v[0] if len(v) == 1 else v) for k, v in qs.items() if k != "token"}
                merged_payload = body if body else (q_payload or None)
                tok = self._extract_token(body)
                status_code, res_wh = runtime.triggers.fire_webhook(trig_id, tok, payload=merged_payload)
                self._send_json(res_wh, status_code)
                return

            # --- Desktop UI control endpoints ---
            if clean_path == "/ui/control":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI action"}, 403)
                    return
                ctrl_act = str(body.get("action", "")).strip()
                if ctrl_act == "set_execution_state":
                    try:
                        st = runtime.set_execution_state(str(body.get("state", "running")))
                        self._send_json({"success": True, "execution_state": st})
                    except Exception as exc:
                        self._send_json({"success": False, "error": str(exc)}, 400)
                    return
                if ctrl_act == "clear_logs":
                    runtime.clear_logs()
                    self._send_json({"success": True})
                    return
                if ctrl_act == "set_policy":
                    try:
                        norm = runtime.set_safety_mode_direct(str(body.get("mode", "full_access")))
                        self._send_json({"success": True, "safety_mode": norm})
                    except Exception as exc:
                        self._send_json({"success": False, "error": str(exc)}, 400)
                    return
                if ctrl_act == "confirm_action":
                    cid = str(body.get("confirmation_id") or "")
                    confirmed = bool(body.get("confirmed", False))
                    res = runtime.policy.resolve_confirmation(cid, confirmed=confirmed)
                    if res.get("status") == "ok":
                        runtime._notify_confirmation_resolved(cid, confirmed)
                        runtime.log(f"אישור פעולה ({cid}): {'אושר' if confirmed else 'נדחה'}")
                    self._send_json({"success": res.get("status") == "ok", **res})
                    return
                if ctrl_act == "send_hint":
                    txt = str(body.get("text", "")).strip()
                    if not txt:
                        self._send_json({"success": False, "error": "Empty hint text"}, 400)
                        return
                    runtime._advice_notes.append(txt)
                    runtime.log(f"הודעה לסוכן: {txt}")
                    self._send_json({"success": True, "advice_notes_count": len(runtime._advice_notes)})
                    return
                if ctrl_act == "restore_backup":
                    res = runtime.backup_hook.restore_backup(
                        path=body.get("path"),
                        backup_id=body.get("backup_id"),
                    )
                    if res.get("status") == "ok":
                        runtime.log(f"שוחזר גיבוי עבור: {res.get('restored_path', '')}")
                    self._send_json({"success": res.get("status") == "ok", **res})
                    return
                self._send_json({"success": False, "error": f"Unknown UI control action: {ctrl_act}"}, 400)
                return

            if clean_path == "/ui/accounts":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI accounts action"}, 403)
                    return
                a_act = str(body.get("action") or "list").strip()
                if a_act == "list":
                    self._send_json(runtime.accounts.list_accounts())
                    return
                if a_act == "create":
                    payload = body.get("account") if isinstance(body.get("account"), dict) else body
                    res = runtime.accounts.create_account(payload)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if a_act == "update":
                    ident = str(body.get("id") or body.get("account_id") or "").strip()
                    patch = body.get("account") if isinstance(body.get("account"), dict) else body
                    res = runtime.accounts.update_account(ident, patch)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if a_act == "delete":
                    res = runtime.accounts.delete_account(str(body.get("id") or body.get("account_id") or ""))
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if a_act == "switch":
                    ident = str(body.get("id") or body.get("account_id") or "").strip()
                    res = runtime.accounts.switch_account(ident, ensure_window=bool(body.get("ensure_window", True)))
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if a_act == "open_login":
                    ident = str(body.get("id") or body.get("account_id") or "").strip() or None
                    d_api = getattr(runtime, "desktop_api", None)
                    if d_api is not None and hasattr(d_api, "open_google_login_window") and bool(body.get("visible", True)):
                        res = d_api.open_google_login_window(str(ident or ""), str(body.get("url") or ""), reason="google_login")
                    else:
                        res = runtime.accounts.open_account_login(
                            ident,
                            url=str(body.get("url") or ""),
                            visible=bool(body.get("visible", True)),
                        )
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if a_act == "inspect_all":
                    self._send_json(runtime.accounts.inspect_all_accounts(cookie_store=runtime.cloud.cookie_store))
                    return
                if a_act == "logout":
                    ident = str(body.get("id") or body.get("account_id") or "").strip() or None
                    res = runtime.accounts.logout_account(ident, cloud_relay=runtime.cloud)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if a_act == "logout_all":
                    res = runtime.accounts.logout_all_accounts(cloud_relay=runtime.cloud)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if a_act == "connect":
                    ident = str(body.get("id") or body.get("account_id") or "").strip()
                    acc = runtime.accounts.resolve_account(ident or None)
                    if acc is None:
                        self._send_json({"success": False, "error": "החשבון לא נמצא"}, 404)
                        return
                    if ident and ident != runtime.accounts.active_account_id:
                        runtime.accounts.switch_account(ident, ensure_window=bool(body.get("ensure_window", True)))
                    s_url = normalize_server_url(body.get("server_url") or acc.get("cloud_server_url") or runtime.cfg.cloud_server_url)
                    s_pin = str(body.get("pin") or acc.get("cloud_pin") or runtime.cfg.cloud_pin).strip()
                    if not s_url:
                        self._send_json({"success": False, "error": "לא הוגדרה כתובת שרת ענן לחשבון זה", "account_id": acc["id"]}, 400)
                        return
                    runtime.cfg.cloud_server_url = s_url
                    if s_pin:
                        runtime.cfg.cloud_pin = s_pin
                    save_config(runtime.cfg)
                    runtime.accounts.sync_active_urls(cloud_server_url=s_url, cloud_pin=s_pin or None)
                    res = runtime.cloud.connect(s_url, s_pin)
                    self._send_json({**res, "account_id": acc["id"], "account_name": acc.get("name", ""), "server_url": s_url, "pin": s_pin})
                    return
                if a_act in ("verify_auth", "open_chooser"):
                    ident = str(body.get("id") or body.get("account_id") or "").strip() or None
                    acc = runtime.accounts.resolve_account(ident)
                    if acc is None:
                        self._send_json({"success": False, "error": "החשבון לא נמצא"}, 404)
                        return
                    acc_prof = str(runtime.accounts.get_profile_dir(acc["id"]))
                    s_url = normalize_server_url(body.get("server_url") or acc.get("cloud_server_url") or runtime.cfg.cloud_server_url)
                    s_pin = str(body.get("pin") or acc.get("cloud_pin") or runtime.cfg.cloud_pin).strip()
                    if a_act == "verify_auth" and not s_url:
                        self._send_json({"success": False, "error": "יש להגדיר כתובת שרת ענן בחשבון זה תחילה"}, 400)
                        return
                    _auth_cmd, _auth_cwd = _cloud_auth_window_command([
                        "--mode",
                        "auth" if a_act == "verify_auth" else "manage",
                        "--server-url",
                        s_url,
                        "--port",
                        str(runtime.cfg.port),
                        "--pin",
                        s_pin,
                        "--profile-dir",
                        acc_prof,
                        "--account-id",
                        acc["id"],
                    ])
                    _popen_kw: dict[str, Any] = {"cwd": _auth_cwd}
                    if sys.platform == "win32":
                        _si = subprocess.STARTUPINFO()
                        _si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                        _si.wShowWindow = 1
                        _popen_kw["startupinfo"] = _si
                    subprocess.Popen(_auth_cmd, **_popen_kw)
                    self._send_json({"success": True, "opened": True, "account_id": acc["id"], "server_url": s_url})
                    return
                if a_act == "auto_provision":
                    d_api = getattr(runtime, "desktop_api", None)
                    if d_api is None or not hasattr(d_api, "auto_provision_project"):
                        self._send_json({"success": False, "error": "הקמת פרויקט אוטומטית זמינה באפליקציית שולחן העבודה"}, 400)
                        return
                    ident = str(body.get("id") or body.get("account_id") or "").strip()
                    tpl = str(body.get("template_url") or "").strip()
                    auto_conn = bool(body.get("auto_connect", True))
                    res = d_api.auto_provision_project(ident, tpl, auto_conn)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if a_act == "auto_provision_status":
                    d_api = getattr(runtime, "desktop_api", None)
                    if d_api is None or not hasattr(d_api, "get_auto_provision_status"):
                        self._send_json({"success": True, "job": None})
                        return
                    ident = str(body.get("id") or body.get("account_id") or "").strip()
                    self._send_json(d_api.get_auto_provision_status(ident))
                    return
                if a_act == "auto_provision_cancel":
                    d_api = getattr(runtime, "desktop_api", None)
                    if d_api is None or not hasattr(d_api, "cancel_auto_provision"):
                        self._send_json({"success": True, "job": None})
                        return
                    ident = str(body.get("id") or body.get("account_id") or "").strip()
                    self._send_json(d_api.cancel_auto_provision(ident))
                    return
                if a_act == "split_eval":
                    d_api = getattr(runtime, "desktop_api", None)
                    if d_api is None or not hasattr(d_api, "split_eval"):
                        self._send_json({"success": False, "error": "split_eval unavailable"}, 400)
                        return
                    ident = str(body.get("id") or body.get("account_id") or "").strip()
                    script = str(body.get("script") or "")
                    cdp_sel = str(body.get("cdp_click_selector") or "")
                    self._send_json(d_api.split_eval(ident, script, cdp_click_selector=cdp_sel))
                    return
                self._send_json({"success": False, "error": f"Unknown accounts action: {a_act}"}, 400)
                return

            if clean_path == "/ui/cloud":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI cloud action"}, 403)
                    return
                c_act = str(body.get("action", "connect")).strip()
                target_acc_id = str(body.get("account_id") or "").strip() or None
                prof_dir = str(runtime.accounts.get_profile_dir(target_acc_id))
                if c_act == "connect":
                    s_url = normalize_server_url(body.get("server_url") if "server_url" in body else runtime.cfg.cloud_server_url)
                    s_pin = str(body.get("pin") if "pin" in body else runtime.cfg.cloud_pin).strip()
                    if "auto_connect" in body:
                        runtime.cfg.cloud_auto_connect = bool(body.get("auto_connect"))
                        runtime.cloud.auto_connect = runtime.cfg.cloud_auto_connect
                    runtime.cfg.cloud_server_url = s_url
                    runtime.cfg.cloud_pin = s_pin
                    save_config(runtime.cfg)
                    runtime.accounts.sync_active_urls(cloud_server_url=s_url, cloud_pin=s_pin)
                    res = runtime.cloud.connect(s_url, s_pin)
                    self._send_json(res)
                    return
                if c_act == "save":
                    s_url = normalize_server_url(body.get("server_url") if "server_url" in body else runtime.cfg.cloud_server_url)
                    s_pin = str(body.get("pin") if "pin" in body else runtime.cfg.cloud_pin).strip()
                    auto_c = bool(body.get("auto_connect", runtime.cfg.cloud_auto_connect))
                    runtime.cfg.cloud_server_url = s_url
                    runtime.cfg.cloud_pin = s_pin
                    runtime.cfg.cloud_auto_connect = auto_c
                    runtime.cloud.server_url = s_url
                    runtime.cloud.pin = s_pin
                    runtime.cloud.auto_connect = auto_c
                    save_config(runtime.cfg)
                    runtime.accounts.sync_active_urls(cloud_server_url=s_url, cloud_pin=s_pin)
                    self._send_json({"success": True, **runtime.cloud.get_status()})
                    return
                if c_act == "disconnect":
                    self._send_json(runtime.cloud.disconnect())
                    return
                if c_act == "clear_auth":
                    self._send_json(runtime.cloud.clear_auth(body.get("server_url")))
                    return
                if c_act == "logout_google":
                    res = runtime.cloud.clear_auth(body.get("server_url"))
                    runtime.cloud.clear_webview_profile_cookies_fallback(prof_dir)
                    self._send_json({**res, "logged_out": True})
                    return
                if c_act == "manage_accounts":
                    mode = str(body.get("mode") or "manage").strip().lower()
                    if mode not in ("manage", "switch", "logout"):
                        mode = "manage"
                    s_url = normalize_server_url(body.get("server_url") or runtime.cfg.cloud_server_url)
                    s_pin = str(body.get("pin") if body.get("pin") is not None else runtime.cfg.cloud_pin).strip()
                    if mode in ("switch", "logout"):
                        runtime.cloud.clear_auth(s_url or None)
                    _auth_cmd2, _auth_cwd2 = _cloud_auth_window_command([
                        "--mode",
                        mode,
                        "--server-url",
                        s_url,
                        "--port",
                        str(runtime.cfg.port),
                        "--pin",
                        s_pin,
                        "--profile-dir",
                        prof_dir,
                        "--account-id",
                        target_acc_id or "",
                    ])
                    _popen_kw2: dict[str, Any] = {"cwd": _auth_cwd2}
                    if sys.platform == "win32":
                        _si2 = subprocess.STARTUPINFO()
                        _si2.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                        _si2.wShowWindow = 1
                        _popen_kw2["startupinfo"] = _si2
                    subprocess.Popen(_auth_cmd2, **_popen_kw2)
                    self._send_json({"success": True, "mode": mode, "opened": True})
                    return
                if c_act == "apply_cookies":
                    s_url = normalize_server_url(body.get("server_url") or runtime.cfg.cloud_server_url)
                    s_pin = str(body.get("pin") if body.get("pin") is not None else runtime.cfg.cloud_pin).strip()
                    if target_acc_id and target_acc_id != runtime.accounts.active_account_id:
                        patch_acc: dict[str, Any] = {}
                        if s_url:
                            patch_acc["cloud_server_url"] = s_url
                        if s_pin:
                            patch_acc["cloud_pin"] = s_pin
                        if patch_acc:
                            runtime.accounts.update_account(target_acc_id, patch_acc)
                    else:
                        if s_url:
                            runtime.cfg.cloud_server_url = s_url
                        if s_pin:
                            runtime.cfg.cloud_pin = s_pin
                        save_config(runtime.cfg)
                        runtime.accounts.sync_active_urls(cloud_server_url=s_url or None, cloud_pin=s_pin or None)
                    res = runtime.cloud.apply_auth_cookies(
                        s_url,
                        str(body.get("cookie_header") or ""),
                        pin=s_pin,
                        auto_connect=bool(body.get("auto_connect", True)),
                    )
                    self._send_json(res)
                    return
                if c_act == "open_auth":
                    s_url = normalize_server_url(body.get("server_url") or runtime.cfg.cloud_server_url)
                    s_pin = str(body.get("pin") if body.get("pin") is not None else runtime.cfg.cloud_pin).strip()
                    if not s_url:
                        self._send_json({"success": False, "error": "יש להזין כתובת שרת תחילה"}, 400)
                        return
                    _auth_cmd3, _auth_cwd3 = _cloud_auth_window_command([
                        "--server-url",
                        s_url,
                        "--port",
                        str(runtime.cfg.port),
                        "--pin",
                        s_pin,
                        "--profile-dir",
                        prof_dir,
                        "--account-id",
                        target_acc_id or "",
                    ])
                    _popen_kw3: dict[str, Any] = {"cwd": _auth_cwd3}
                    if sys.platform == "win32":
                        _si3 = subprocess.STARTUPINFO()
                        _si3.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                        _si3.wShowWindow = 1
                        _popen_kw3["startupinfo"] = _si3
                    subprocess.Popen(_auth_cmd3, **_popen_kw3)
                    self._send_json({"success": True, "opened": True})
                    return
                self._send_json({"success": False, "error": f"Unknown cloud action: {c_act}"}, 400)
                return

            if clean_path == "/ui/chat":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI chat action"}, 403)
                    return
                chat_act = str(body.get("action", "")).strip()
                acc_id = str(body.get("account_id") or "").strip() or None
                bridge = runtime.accounts.get_bridge(acc_id, ensure_window=(chat_act in ("send", "new_chat", "select_chat", "toggle_window", "navigate", "sync_and_reload")))
                if chat_act == "send":
                    res = bridge.send_message(str(body.get("text") or ""), body.get("files") or [])
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "new_chat":
                    res = bridge.new_chat()
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "select_chat":
                    res = bridge.select_chat(str(body.get("title") or ""))
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "sync_history":
                    res = bridge.sync_history()
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "sync_and_reload":
                    res = bridge.reload_and_sync()
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "retry":
                    res = bridge.retry_last_error()
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "stop":
                    res = bridge.stop_generation()
                    self._send_json(res)
                    return
                if chat_act == "expand_thoughts":
                    t_idx = body.get("turn_index")
                    res = bridge.expand_thoughts(
                        int(t_idx) if t_idx is not None else None,
                        expand_details=bool(body.get("expand_details", True)),
                        expand_only=bool(body.get("expand_only", False)),
                    )
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "save_pasted_image":
                    raw_b64 = str(body.get("data_url") or body.get("base64") or "").strip()
                    fname = str(body.get("filename") or "pasted_image.png").strip()
                    if not raw_b64:
                        self._send_json({"success": False, "error": "חסר מידע של תמונה"}, 400)
                        return
                    ext = "png"
                    if raw_b64.startswith("data:image/"):
                        head, _, payload_b64 = raw_b64.partition(",")
                        mime_ext = head[11:].split(";")[0].strip().lower()
                        ext_map = {"png": "png", "jpeg": "jpg", "jpg": "jpg", "webp": "webp", "gif": "gif", "bmp": "bmp"}
                        ext = ext_map.get(mime_ext, "png")
                        raw_b64 = payload_b64
                    elif "." in fname:
                        cand = fname.rsplit(".", 1)[-1].lower()
                        if cand in ("png", "jpg", "jpeg", "webp", "gif", "bmp"):
                            ext = "jpg" if cand == "jpeg" else cand
                    try:
                        img_bytes = base64.b64decode(raw_b64, validate=False)
                        if not img_bytes or len(img_bytes) > 16 * 1024 * 1024:
                            self._send_json({"success": False, "error": "גודל התמונה אינו תקין (מקסימום 16MB)"}, 400)
                            return
                        runtime.cfg.captures_dir.mkdir(parents=True, exist_ok=True)
                        out_name = f"pasted_{int(time.time() * 1000)}_{secrets.token_hex(3)}.{ext}"
                        out_path = (runtime.cfg.captures_dir / out_name).resolve()
                        out_path.write_bytes(img_bytes)
                        self._send_json({"success": True, "path": str(out_path), "name": fname or out_name, "size": len(img_bytes)})
                    except Exception as exc:
                        self._send_json({"success": False, "error": str(exc)}, 400)
                    return
                if chat_act == "toggle_mic":
                    res = bridge.toggle_mic()
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "get_modes":
                    res = bridge.get_modes()
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "select_mode":
                    res = bridge.select_mode(str(body.get("title") or ""))
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "answer_question":
                    res = bridge.answer_question(
                        option_indices=body.get("option_indices") or [],
                        other_text=str(body.get("other_text") or ""),
                        submit=bool(body.get("submit", True)),
                        skip=bool(body.get("skip", False)),
                    )
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "toggle_window":
                    vis = body.get("visible") if "visible" in body else None
                    res = bridge.toggle_window(vis)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "browser_nav":
                    res = bridge.browser_nav(str(body.get("nav_action") or "navigate"), str(body.get("url") or ""))
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "navigate":
                    res = bridge.browser_nav("navigate", str(body.get("url") or ""))
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if chat_act == "poll_now":
                    self._send_json(bridge.poll_once())
                    return
                if chat_act == "inspect_dom":
                    self._send_json(bridge.inspect_dom())
                    return
                if chat_act == "set_url":
                    new_url = str(body.get("studio_url") or "").strip()
                    if new_url and (not acc_id or acc_id == runtime.accounts.active_account_id):
                        runtime.cfg.studio_url = new_url
                        save_config(runtime.cfg)
                        runtime.accounts.sync_active_urls(studio_url=new_url)
                    elif new_url and acc_id:
                        runtime.accounts.update_account(acc_id, {"studio_url": new_url})
                    res = bridge.set_studio_url(new_url)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                self._send_json({"success": False, "error": f"Unknown chat action: {chat_act}"}, 400)
                return

            if clean_path == "/ui/triggers":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI triggers action"}, 403)
                    return
                t_act = str(body.get("action") or "list").strip()
                t_acc = str(body.get("account_id") or "").strip() or None
                if t_act == "list":
                    self._send_json(runtime.triggers.list_triggers(include_history=True, account_id=t_acc))
                    return
                if t_act == "sync_chats":
                    eff_acc = t_acc or runtime.accounts.active_account_id
                    dapi = getattr(runtime, "desktop_api", None)
                    synced_via_dock = False
                    if dapi is not None and hasattr(dapi, "chat_view_action"):
                        try:
                            d_res = dapi.chat_view_action("sync_history", "", eff_acc)
                            if isinstance(d_res, dict) and d_res.get("success") and (d_res.get("history") or not d_res.get("busy")):
                                synced_via_dock = bool(d_res.get("history"))
                        except Exception:
                            pass
                    if not synced_via_dock:
                        br = runtime.accounts.get_bridge(t_acc, ensure_window=True)
                        if br.status in ("idle", "starting"):
                            deadline = time.time() + 18.0
                            while time.time() < deadline:
                                if br.status in ("ready", "running", "needs_login"):
                                    break
                                time.sleep(0.35)
                        if br.status == "needs_login":
                            out_nl = runtime.triggers.list_triggers(include_history=True, account_id=t_acc)
                            out_nl["success"] = False
                            out_nl["needs_login"] = True
                            out_nl["error"] = "נדרשת התחברות לגוגל בפרופיל זה כדי למשוך את רשימת השיחות"
                            self._send_json(out_nl)
                            return
                        for _stry in range(3):
                            sh_res = br.sync_history()
                            if sh_res.get("history"):
                                break
                            time.sleep(0.55)
                    self._send_json(runtime.triggers.list_triggers(include_history=True, account_id=t_acc))
                    return
                if t_act == "create":
                    res = runtime.triggers.create_trigger(body.get("trigger") if isinstance(body.get("trigger"), dict) else body)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if t_act == "update":
                    tid = str(body.get("id") or "").strip()
                    patch = body.get("trigger") if isinstance(body.get("trigger"), dict) else body
                    res = runtime.triggers.update_trigger(tid, patch)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if t_act == "delete":
                    res = runtime.triggers.delete_trigger(str(body.get("id") or ""))
                    self._send_json(res, 200 if res.get("success") else 404)
                    return
                if t_act == "toggle":
                    en = body.get("enabled") if "enabled" in body else None
                    res = runtime.triggers.toggle_trigger(str(body.get("id") or ""), enabled=en)
                    self._send_json(res, 200 if res.get("success") else 404)
                    return
                if t_act == "run_now":
                    res = runtime.triggers.run_trigger(str(body.get("id") or ""), payload=body.get("payload"), source="manual", async_run=True)
                    self._send_json(res, 200 if res.get("success") else 400)
                    return
                if t_act == "reset_chat":
                    res = runtime.triggers.reset_bound_chat(str(body.get("id") or ""))
                    self._send_json(res, 200 if res.get("success") else 404)
                    return
                if t_act == "regen_secret":
                    res = runtime.triggers.regenerate_webhook_secret(str(body.get("id") or ""))
                    self._send_json(res, 200 if res.get("success") else 404)
                    return
                self._send_json({"success": False, "error": f"Unknown triggers action: {t_act}"}, 400)
                return

            if clean_path == "/ui/clipboard":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI clipboard action"}, 403)
                    return
                cb_act = str(body.get("action") or "read").strip()
                if cb_act == "write":
                    ok = _write_clipboard_text(runtime, str(body.get("text") or ""))
                    self._send_json({"success": ok})
                    return
                self._send_json({"success": True, "text": _read_clipboard_text(runtime)})
                return

            if clean_path == "/ui/settings":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI settings update"}, 403)
                    return
                try:
                    # 1. Per-tool permissions
                    if body.get("reset_safe_defaults"):
                        rules = runtime.policy.set_tool_rules(
                            allowed_tools=[],
                            disabled_tools=[],
                            confirm_tools=[],
                        )
                        runtime.cfg.allowed_tools = rules["allowed_tools"]
                        runtime.cfg.disabled_tools = rules["disabled_tools"]
                        runtime.cfg.confirm_tools = rules["confirm_tools"]
                    elif "allowed_tools" in body or "disabled_tools" in body or "confirm_tools" in body:
                        rules = runtime.policy.set_tool_rules(
                            allowed_tools=body.get("allowed_tools"),
                            disabled_tools=body.get("disabled_tools"),
                            confirm_tools=body.get("confirm_tools"),
                        )
                        runtime.cfg.allowed_tools = rules["allowed_tools"]
                        runtime.cfg.disabled_tools = rules["disabled_tools"]
                        runtime.cfg.confirm_tools = rules["confirm_tools"]

                    # 2. Server settings (also accept top-level toggles like auto_start_windows / minimize_to_tray)
                    srv = dict(body.get("server_config")) if isinstance(body.get("server_config"), dict) else {}
                    for _top_key in ("auto_start_windows", "minimize_to_tray", "auto_close_agent_browser", "focus_steal_policy", "task_complete_notify", "agent_background_launch", "onboarding_completed", "studio_url", "safety_mode", "voice_hotkey_enabled", "voice_hotkey_key", "voice_send_delay_ms", "voice_hotkey_global"):
                        if _top_key in body and _top_key not in srv:
                            srv[_top_key] = body[_top_key]
                    if srv.get("safety_mode") in ("safe", "full_access"):
                        mode = runtime.policy.set_mode(srv["safety_mode"])
                        runtime.cfg.safety_mode = mode
                    if srv.get("workspace_dir"):
                        new_ws = Path(str(srv["workspace_dir"])).expanduser().resolve()
                        if new_ws.exists() and new_ws.is_dir():
                            runtime.cfg.workspace_dir = new_ws
                            runtime.env_tools.workspace_dir = new_ws
                    if "allow_outside_workspace" in srv:
                        val = bool(srv["allow_outside_workspace"])
                        runtime.cfg.allow_outside_workspace = val
                        runtime.env_tools.allow_outside_workspace = val
                    if "require_auth" in srv:
                        runtime.cfg.require_auth = bool(srv["require_auth"])
                    if srv.get("default_exec_timeout") is not None:
                        t_val = max(1, int(srv["default_exec_timeout"]))
                        runtime.cfg.default_exec_timeout = t_val
                        runtime.env_tools.default_timeout = t_val
                    if srv.get("max_output_chars") is not None:
                        m_val = max(2000, int(srv["max_output_chars"]))
                        runtime.cfg.max_output_chars = m_val
                        runtime.env_tools.max_output_chars = m_val
                    if srv.get("studio_url") is not None:
                        new_studio_url = str(srv["studio_url"]).strip()
                        if new_studio_url and new_studio_url != runtime.cfg.studio_url:
                            runtime.cfg.studio_url = new_studio_url
                            runtime.accounts.sync_active_urls(studio_url=new_studio_url)
                            runtime.chat_bridge.set_studio_url(new_studio_url)
                    if "auto_start_windows" in srv:
                        auto_win = bool(srv["auto_start_windows"])
                        runtime.cfg.auto_start_windows = auto_win
                        set_windows_autostart(auto_win, runtime.cfg.base_dir, runtime.cfg.port)
                    if "minimize_to_tray" in srv:
                        mtt = bool(srv["minimize_to_tray"])
                        runtime.cfg.minimize_to_tray = mtt
                        d_api = getattr(runtime, "desktop_api", None)
                        if d_api is not None and hasattr(d_api, "set_minimize_to_tray"):
                            d_api.set_minimize_to_tray(mtt)
                    if "auto_close_agent_browser" in srv:
                        runtime.cfg.auto_close_agent_browser = bool(srv["auto_close_agent_browser"])
                    if "focus_steal_policy" in srv:
                        fp = str(srv["focus_steal_policy"] or "").strip().lower()
                        if fp in ("ask", "allow", "block"):
                            runtime.cfg.focus_steal_policy = fp
                    if "task_complete_notify" in srv:
                        runtime.cfg.task_complete_notify = bool(srv["task_complete_notify"])
                    if "agent_background_launch" in srv:
                        abg = bool(srv["agent_background_launch"])
                        runtime.cfg.agent_background_launch = abg
                        if not abg:
                            d_api = getattr(runtime, "desktop_api", None)
                            if d_api is not None and hasattr(d_api, "untrack_agent_windows"):
                                d_api.untrack_agent_windows(clear_all=True, clear_claimed=True)
                    if "onboarding_completed" in srv:
                        runtime.cfg.onboarding_completed = bool(srv["onboarding_completed"])
                    _voice_changed = False
                    if "voice_hotkey_enabled" in srv:
                        runtime.cfg.voice_hotkey_enabled = bool(srv["voice_hotkey_enabled"])
                        _voice_changed = True
                    if str(srv.get("voice_hotkey_key") or "").strip():
                        runtime.cfg.voice_hotkey_key = str(srv["voice_hotkey_key"]).strip()[:64]
                        _voice_changed = True
                    if srv.get("voice_send_delay_ms") is not None:
                        runtime.cfg.voice_send_delay_ms = max(500, min(4000, int(srv["voice_send_delay_ms"])))
                        _voice_changed = True
                    if "voice_hotkey_global" in srv:
                        runtime.cfg.voice_hotkey_global = bool(srv["voice_hotkey_global"])
                        _voice_changed = True
                    if _voice_changed:
                        d_api = getattr(runtime, "desktop_api", None)
                        if d_api is not None and hasattr(d_api, "set_voice_hotkey_config"):
                            d_api.set_voice_hotkey_config(
                                enabled=runtime.cfg.voice_hotkey_enabled,
                                key=runtime.cfg.voice_hotkey_key,
                                delay_ms=runtime.cfg.voice_send_delay_ms,
                                global_mode=runtime.cfg.voice_hotkey_global,
                            )

                    save_config(runtime.cfg)

                    # 3. Optional cua-driver config updates via set_config
                    drv = body.get("driver_config") if isinstance(body.get("driver_config"), dict) else {}
                    drv_results = []
                    for key, value in drv.items():
                        if value is None:
                            continue
                        drv_results.append(runtime.cua.call_tool("set_config", {"key": str(key), "value": value}))
                    if drv_results:
                        runtime._cua_cache_ts = 0.0

                    runtime.log("הגדרות המערכת והכלים נשמרו והוחלו")
                    self._send_json({
                        "success": True,
                        "tool_rules": runtime.policy.get_tool_rules(),
                        "server_config": runtime.cfg.to_public_dict(),
                        "driver_updates": drv_results,
                    })
                except Exception as exc:
                    self._send_json({"success": False, "error": str(exc)}, 400)
                return

            if clean_path == "/ui/onboarding":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized UI onboarding update"}, 403)
                    return
                completed = bool(body.get("completed", True))
                runtime.cfg.onboarding_completed = completed
                save_config(runtime.cfg)
                self._send_json({
                    "success": True,
                    "onboarding_completed": runtime.cfg.onboarding_completed,
                    "needs_onboarding": runtime.needs_onboarding(),
                })
                return

            if clean_path == "/ui/window/show":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized window action"}, 403)
                    return
                d_api = getattr(runtime, "desktop_api", None)
                if d_api is not None and hasattr(d_api, "restore_from_tray"):
                    d_api.restore_from_tray()
                self._send_json({"success": True})
                return

            if clean_path == "/ui/update":
                if not self._is_local_ui_request():
                    self._send_json({"success": False, "error": "Unauthorized update action"}, 403)
                    return
                u_act = str(body.get("action") or "check").strip().lower()
                if u_act == "download":
                    self._send_json(runtime.updater.start_download())
                    return
                if u_act == "install":
                    d_api = getattr(runtime, "desktop_api", None)
                    def _clean_shutdown() -> None:
                        if d_api is not None and hasattr(d_api, "exit_app"):
                            d_api.exit_app()
                        else:
                            try:
                                runtime.triggers.stop()
                                runtime.accounts.stop_all()
                                runtime.cloud.stop_sync()
                                runtime.cua.close()
                            except Exception:
                                pass
                    self._send_json(runtime.updater.install_downloaded(shutdown_callback=_clean_shutdown))
                    return
                self._send_json(runtime.updater.check_for_updates(manual=bool(body.get("manual", True))))
                return

            # --- Standard Control Bridge POST Endpoints ---
            if clean_path in ("/pair_request", "/api/pair_request", "/pair", "/api/pair"):
                ok, tok = self._is_authorized(body)
                if ok:
                    self._send_json({"success": True, "status": "already_authorized", "token": tok})
                    return
                new_tok = runtime.tokens.issue_token()
                self._send_json({"success": True, "status": "approved", "token": new_tok})
                return

            ok, _tok = self._is_authorized(body)
            if not ok:
                self._send_json({"success": False, "error": "Unauthorized. Pair via /pair_request."}, 401)
                return

            if clean_path == "/hint":
                txt = str(body.get("text", "")).strip()
                if txt:
                    runtime._advice_notes.append(txt)
                    runtime.log(f"הודעה לסוכן: {txt}")
                self._send_json({"status": "ok", "authenticated": True})
                return

            if clean_path == "/policy":
                mode = body.get("mode")
                if mode:
                    res = runtime.execute_action("set_policy", {"mode": mode})
                else:
                    res = runtime.execute_action("get_policy", {})
                self._send_json(res)
                return

            if clean_path == "/confirm":
                res = runtime.execute_action("confirm_action", body)
                self._send_json(res)
                return

            action = str(body.get("action", ""))
            params = body.get("params") if isinstance(body.get("params"), dict) else {}
            merged = dict(params)
            for k, v in body.items():
                if k not in ("action", "params", "token") and k not in merged:
                    merged[k] = v

            res = runtime.execute_action(action, merged)
            self._send_json(res)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return BridgeHandler


def start_embedded_server(
    *,
    port: int | None = None,
    safety_mode: str | None = None,
) -> tuple[ControlBridgeRuntime, ThreadedHTTPServer, threading.Thread]:
    cfg = load_config(port_override=port)
    if safety_mode:
        cfg.safety_mode = safety_mode
    runtime = ControlBridgeRuntime(cfg)
    httpd = ThreadedHTTPServer((cfg.host, cfg.port), make_handler(runtime))
    runtime.log(f"שרת השליטה הופעל בכתובת http://{cfg.host}:{cfg.port} (מצב={runtime.policy.mode})")
    runtime.cloud.maybe_auto_connect()
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    return runtime, httpd, th


def main() -> int:
    parser = argparse.ArgumentParser(description="Cua Control Server (MIT cua-driver + Google ADK EnvironmentToolset)")
    parser.add_argument("--port", type=int, default=None, help="Override listen port (default: 9989)")
    parser.add_argument("--safety-mode", choices=["full_access", "safe"], default=None)
    args = parser.parse_args()

    cfg = load_config(port_override=args.port)
    if args.safety_mode:
        cfg.safety_mode = args.safety_mode

    runtime = ControlBridgeRuntime(cfg)
    httpd = ThreadedHTTPServer((cfg.host, cfg.port), make_handler(runtime))
    runtime.log(f"שרת השליטה הופעל בכתובת http://{cfg.host}:{cfg.port} (מצב={runtime.policy.mode})")
    runtime.cloud.maybe_auto_connect()
    print(f"cua-control-server listening on http://{cfg.host}:{cfg.port} (safety_mode={runtime.policy.mode})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runtime.triggers.stop()
        runtime.accounts.stop_all()
        runtime.cloud.stop_sync()
        runtime.cua.close()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
