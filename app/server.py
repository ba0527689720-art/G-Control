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
from .config import APP_VERSION, ServerConfig, get_app_base_dir, load_config, resolve_app_asset, save_config, set_windows_autostart
from .updater import UpdateManager
from .cua_adapter import CUA_TOOLS, CuaDriverAdapter
from .env_tools import LocalEnvironmentToolset
from .interactions_agent import InteractionsAgentLoop
from .policy import Decision, MUTATING_ENV_TOOLS, READ_ONLY_TOOLS, PolicyEngine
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
    {"name": "get_accessibility_tree", "category": "תצפית וחלונות", "description": "קריאת עץ נגישות מדור קודם לתאימות לאחור", "mutating": False},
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
    {"name": "start_recording", "category": "סמן והקלטה", "description": "התחלת הקלטת מסלול פעולות הסוכן", "mutating": True},
    {"name": "stop_recording", "category": "סמן והקלטה", "description": "עצירת הקלטת פעולות ושמירת התוצר", "mutating": False},
    {"name": "get_recording_state", "category": "סמן והקלטה", "description": "בדיקת סטטוס מקליט הפעולות", "mutating": False},
    {"name": "replay_trajectory", "category": "סמן והקלטה", "description": "הפעלה מחדש של מסלול פעולות מוקלט", "mutating": True},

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
    {"name": "install_ffmpeg", "category": "מערכת והגדרות דרייבר", "description": "בדיקה/עזר להתקנת ffmpeg להקלטות וידאו", "mutating": True},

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
            {"id": "obs_windows", "title": "רשימת חלונות ואפליקציות", "description": "זיהוי חלונות פתוחים ואפליקציות רצות", "tools": ["list_windows", "list_apps", "debug_window_info"], "safe_default": "allowed"},
            {"id": "obs_uia", "title": "קריאת ממשק הנגישות של חלון", "description": "קריאת כפתורים, שדות וטקסט מתוך חלונות", "tools": ["get_window_state", "get_accessibility_tree", "inspect_ui", "verify_state"], "safe_default": "allowed"},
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
            {"id": "pc_keyboard", "title": "הקלדת טקסט וקיצורי מקשים", "description": "הזנת טקסט, מילוי שדות ולחיצות מקלדת", "tools": ["type_text", "type_text_chars", "set_value", "type", "press_key", "hotkey"], "safe_default": "ask"},
            {"id": "pc_apps", "title": "פתיחה, סגירה וניהול חלונות", "description": "הפעלה וסגירה של תוכנות והזזת חלונות", "tools": ["launch_app", "open_app", "kill_app", "close_app", "bring_to_front", "set_window_frame", "invoke_menu"], "safe_default": "ask"},
            {"id": "pc_clip_read", "title": "קריאה מלוח ההעתקה (Clipboard)", "description": "קריאת טקסט מועתק מהלוח", "tools": ["clipboard_read"], "safe_default": "allowed"},
            {"id": "pc_clip_write", "title": "כתיבה ללוח ההעתקה (Clipboard)", "description": "העתקת תוכן ללוח המערכת", "tools": ["clipboard_write"], "safe_default": "ask"},
            {"id": "pc_scripts", "title": "הרצת רצפי פעולות וסקריפטים", "description": "ביצוע מקבץ פעולות מחשב בקריאה אחת", "tools": ["run_steps", "run_script"], "safe_default": "ask"},
        ],
    },
    {
        "id": "browser_control",
        "title": "שליטה בדפדפן וכרום",
        "description": "קריאת דפים, ניווט, לחיצות, מילוי טפסים והורדות בדפדפן",
        "items": [
            {"id": "br_read", "title": "קריאת מצב הדף והכרטיסיות", "description": "קריאת מבנה הדף (DOM), טקסט וכרטיסיות פתוחות", "tools": ["get_browser_state", "page"], "safe_default": "allowed"},
            {"id": "br_nav", "title": "חיבור וניווט לכתובות URL", "description": "פתיחת דפים וחיבור לכרום או דפדפן פנימי", "tools": ["browser_prepare", "browser_navigate", "browser_motion_policy"], "safe_default": "ask"},
            {"id": "br_interact", "title": "לחיצות, הקלדה ובחירה בדף", "description": "לחיצה על כפתורים, מילוי טפסים וגלילה בדף", "tools": ["browser_click", "browser_type", "browser_select", "browser_pointer"], "safe_default": "ask"},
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
            {"id": "rec_run", "title": "התחלת הקלטת מסך והפעלת מסלול", "description": "הקלטת פעולות והרצה חוזרת שלהן", "tools": ["start_recording", "replay_trajectory"], "safe_default": "ask"},
            {"id": "sys_admin", "title": "הרצת סוכן אוטונומי והגדרות דרייבר", "description": "הפעלת סוכן, שינוי מדיניות ותוספי דרייבר", "tools": ["agent_run", "set_policy", "set_config", "install_extension", "install_ffmpeg"], "safe_default": "ask"},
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


def _format_target(act: str, params: dict[str, Any]) -> str:
    for key in ("path", "command", "url", "target", "app", "name", "task_id", "query", "pid"):
        val = params.get(key)
        if val is not None and str(val).strip():
            txt = str(val).strip()
            return txt[:72] + ("..." if len(txt) > 72 else "")
    if "x" in params and "y" in params:
        return f"({params.get('x')}, {params.get('y')})"
    if "window_id" in params:
        return f"window:{params.get('window_id')}"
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
        self.updater = UpdateManager(log_fn=self.log)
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
        self._cua_cache: dict[str, Any] = {}
        self._cua_cache_ts: float = 0.0
        self._confirmation_callbacks: list[Any] = []
        self._cb_lock = threading.Lock()
        self.cloud = CloudRelayManager(
            cfg=cfg,
            execute_fn=self.execute_action,
            pc_info_fn=self.get_pc_info_snapshot,
            log_fn=self.log,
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
        )
        self.triggers.start()

    @property
    def chat_bridge(self) -> StudioChatBridge:
        return self.accounts.get_active_bridge(ensure_window=False)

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

    def log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"● {stamp} {message}"
        self._logs.append(line)
        try:
            with self._log_lock:
                self.cfg.logs_dir.mkdir(parents=True, exist_ok=True)
                if self._log_file.exists() and self._log_file.stat().st_size > 2 * 1024 * 1024:
                    tail = self._log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
                    self._log_file.write_text("\n".join(tail) + "\n", encoding="utf-8")
                day_stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                with open(self._log_file, "a", encoding="utf-8") as fp:
                    fp.write(f"[{day_stamp}] {message}\n")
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
        if not force and self._cua_cache and (now - self._cua_cache_ts) < 12.0:
            return dict(self._cua_cache)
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
        if act not in browser_tools:
            return
        ok = bool(res.get("success", False))
        url = self._extract_agent_browser_url(params, res)
        if not ok and act not in ("browser_navigate", "account_chat_navigate"):
            return
        low_url = str(url or "").lower()
        if any(h in low_url for h in ("aistudio.google.com", "accounts.google.com", "consent.google.com", "about:", "chrome://", "edge://")):
            return
        if act == "account_chat_navigate" and not low_url:
            return
        acc_id = self._resolve_agent_browser_account(params, res, explicit_account_id=account_id)
        with self._state_lock:
            self.agent_browser_active = True
            self.agent_browser_last_ts = time.time()
            self.agent_browser_account_id = acc_id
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
        is_chat_running = bool(chat_summary.get("running"))
        with self._state_lock:
            if self._prev_chat_running and not is_chat_running:
                if bool(getattr(self.cfg, "auto_close_agent_browser", False)) and self.agent_browser_active:
                    self.agent_browser_close_seq += 1
                    self.agent_browser_active = False
            self._prev_chat_running = is_chat_running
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
            "onboarding_completed": bool(self.cfg.onboarding_completed),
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
            return {"success": True, "status": "ok"}

        gate_err = self._wait_if_paused_or_stopped(act)
        if gate_err is not None:
            return gate_err

        confirmation_id = params.get("confirmation_id")
        explicit_confirmed = bool(params.get("confirmed", False))

        decision, conf = self.policy.evaluate(
            act,
            params,
            confirmation_id=confirmation_id,
            explicit_confirmed=explicit_confirmed,
        )
        if decision == Decision.ASK_USER and conf is not None:
            conf_dump = conf.model_dump()
            self.log(f"ממתין לאישור משתמש: {act} ({_format_target(act, params)})")
            self._notify_confirmation_required(conf_dump)
            return {
                "success": False,
                "status": "confirmation_required",
                "requires_confirmation": True,
                "tool_confirmation": conf_dump,
            }
        if decision == Decision.DENY:
            self.log(f"פעולה נדחתה או חסומה בהגדרות הכלים: {act}")
            return {"success": False, "status": "denied", "error": f"Action '{act}' was rejected or disabled."}

        track_live = act not in DIAGNOSTIC_PASSTHROUGH_ACTIONS
        if track_live:
            target_str = _format_target(act, params)
            with self._state_lock:
                self.current_action = {"action": act, "target": target_str, "started_at": time.time()}
            if act not in ("list_windows", "get_screen_size", "get_cursor_position"):
                self.log(f"מבצע: {act}" + (f" ({target_str})" if target_str != "-" else ""))

        try:
            return self._dispatch_action(act, params)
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
                "show_summary_popup": True,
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
                    "show_summary_popup": True,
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
        if act == "agent_run":
            res = self.agent.run(
                prompt=str(params.get("prompt", "")),
                previous_interaction_id=params.get("previous_interaction_id"),
                max_turns=int(params.get("max_turns", 8)),
                system_instruction=params.get("system_instruction"),
            )
            return {"success": res.get("status") == "ok", **res}

        # --- Legacy compatibility overrides before raw CUA_TOOLS pass-through ---
        if act == "press_key":
            clean = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source")}
            modifiers = clean.pop("modifiers", None)
            if isinstance(modifiers, list) and modifiers and clean.get("key"):
                hk_args = {k: v for k, v in clean.items() if k != "key"}
                hk_args["keys"] = [str(m) for m in modifiers] + [str(clean["key"])]
                return self.cua.call_tool("hotkey", hk_args)
            return self.cua.call_tool("press_key", clean)

        if act == "clipboard_read":
            clean = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source")}
            clean.setdefault("include_text", True)
            return self.cua.call_tool("clipboard_read", clean)

        if act == "scroll":
            clean = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source")}
            if "amount" in clean:
                amt = int(clean["amount"])
                if amt > 50:
                    clean["amount"] = max(1, min(50, round(amt / 60)))
            if "target" not in clean and "pid" not in clean and "window_id" not in clean and "element_token" not in clean:
                clean["target"] = {"kind": "desktop", "display_id": "primary"}
                clean.setdefault("scope", "desktop")
            return self.cua.call_tool("scroll", clean)

        if act in ("click", "double_click", "right_click"):
            clean = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source", "norm")}
            if "clicks" in clean and act == "click":
                clean["count"] = int(clean.pop("clicks"))
            else:
                clean.pop("clicks", None)
            if "target" not in clean and "pid" not in clean and "window_id" not in clean and "element_token" not in clean:
                clean["target"] = {"kind": "desktop", "display_id": "primary"}
                clean.setdefault("delivery_mode", "foreground")
            return self.cua.call_tool(act, clean)

        # --- Cua Driver native & browser actions ---
        if act in CUA_TOOLS:
            clean_args = {k: v for k, v in params.items() if k not in ("confirmation_id", "confirmed", "source")}
            res = self.cua.call_tool(act, clean_args)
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
            return self.cua.call_tool("launch_app", args)
        if act == "close_app":
            if params.get("pid"):
                return self.cua.call_tool("kill_app", {"pid": int(params["pid"])})
            target = str(params.get("target") or params.get("name") or "").strip().lower()
            apps = self.cua.call_tool("list_windows", {"on_screen_only": False})
            for w in apps.get("windows") or []:
                if target and (target in str(w.get("app_name", "")).lower() or target in str(w.get("title", "")).lower()):
                    return self.cua.call_tool("kill_app", {"pid": int(w["pid"])})
            return {"success": False, "error": f"No running window matched '{target}'."}
        if act == "type":
            clean = {k: v for k, v in params.items() if k not in ("source", "press_enter")}
            res = self.cua.call_tool("type_text", clean)
            if res.get("success") and params.get("press_enter"):
                self.cua.call_tool("press_key", {"key": "return", "scope": "desktop"})
            return res
        if act == "wait":
            secs = float(params.get("duration_sec", params.get("duration", params.get("seconds", 1.0))))
            time.sleep(max(0.0, min(secs, 30.0)))
            return self.cua.legacy_desktop_capture()

        return {"success": False, "error": f"Unknown action: {act}"}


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
                cap = runtime.cua.legacy_desktop_capture()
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
                    for _top_key in ("auto_start_windows", "minimize_to_tray", "auto_close_agent_browser", "onboarding_completed", "studio_url", "safety_mode"):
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
                    if "onboarding_completed" in srv:
                        runtime.cfg.onboarding_completed = bool(srv["onboarding_completed"])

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
