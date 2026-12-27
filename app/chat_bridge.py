# -*- coding: utf-8 -*-
"""Hidden background WebView bridge for Google AI Studio live chat sync."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .config import ServerConfig


_STATIC_HE_LABELS: dict[str, str] = {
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
    "default": "ברירת מחדל",
    "plan": "תכנון",
    "max": "מקסימום",
    "block": "מקסימום",
    "fast": "מהיר",
    "flash": "מהיר",
}

_HE_CHAR_RE = re.compile(r"[\u0590-\u05FF]")
_EN_CHAR_RE = re.compile(r"[A-Za-z]")


def _needs_hebrew_translation(text: str) -> bool:
    s = (text or "").strip()
    if len(s) < 2:
        return False
    en_cnt = len(_EN_CHAR_RE.findall(s))
    if en_cnt < 2:
        return False
    he_cnt = len(_HE_CHAR_RE.findall(s))
    if he_cnt >= 2 and he_cnt >= en_cnt * 0.45:
        return False
    return True


def _translate_duration_he(dur: str) -> str:
    s = (dur or "").strip()
    if not s:
        return ""
    s = re.sub(r"(\d+(?:\.\d+)?)\s*minutes?|\bmins?\b", lambda m: f"{m.group(1)} דק׳", s, flags=re.I)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*seconds?|\bsecs?\b", lambda m: f"{m.group(1)} שניות", s, flags=re.I)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*m\b", lambda m: f"{m.group(1)} דק׳", s, flags=re.I)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*s\b", lambda m: f"{m.group(1)} שנ׳", s, flags=re.I)
    return s


def _translate_mode_he(title: str, desc: str = "") -> str:
    t = (title or "").strip()
    d = (desc or "").strip()
    low_t = t.lower()
    low_d = d.lower()
    if not t:
        return "ברירת מחדל"
    if low_t in ("default", "ברירת מחדל"):
        return "ברירת מחדל"
    if low_t in ("plan", "תכנון"):
        return "תכנון"
    if low_t in ("max", "block") or "max" in low_d:
        return "מקסימום"
    if "think" in low_t or "חשיב" in low_t:
        return "חשיבה"
    if low_t in ("fast", "flash") or "fast" in low_t:
        return "מהיר"
    inst = _instant_hebrew_header(t)
    if inst is not None:
        return inst
    return t


def _instant_hebrew_error(err: str) -> str:
    s = (err or "").strip()
    if not s:
        return ""
    low = s.lower()
    if any(k in low for k in ("quota", "rate-limit", "rate limit", "resource exhausted", "too many requests", "token limit", "context length")):
        return "חריגה ממגבלת הבקשות / הטוקנים (Quota / Rate Limit)"
    if any(k in low for k in ("unauthenticated", "permission denied", "sign in", "login")):
        return "נדרש אימות מחדש מול חשבון גוגל"
    return "שגיאה בהפקת התשובה"


def _instant_hebrew_header(text: str) -> str | None:
    s = (text or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in _STATIC_HE_LABELS:
        return _STATIC_HE_LABELS[low]

    m = re.match(r"^thought\s+for\s+(.+)$", low)
    if m:
        return f"חשב במשך {_translate_duration_he(m.group(1))}"

    m = re.match(r"^ran\s+for\s+(.+)$", low)
    if m:
        return f"רץ במשך {_translate_duration_he(m.group(1))}"

    m = re.match(r"^worked\s+for\s+(.+)$", low)
    if m:
        return f"עבד במשך {_translate_duration_he(m.group(1))}"

    m = re.match(r"^edited\s+(\d+)\s+files?$", low)
    if m:
        return f"ערך {m.group(1)} קבצים"

    m = re.match(r"^running\s+for\s+(.+)$", low)
    if m:
        return f"רץ כבר {_translate_duration_he(m.group(1))}"

    m = re.match(r"^thinking\s+for\s+(.+)$", low)
    if m:
        return f"חושב כבר {_translate_duration_he(m.group(1))}"

    return None


_TR_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_TR_COOLDOWN_LOCK = threading.Lock()
_TR_ENDPOINT_COOLDOWN_UNTIL: dict[str, float] = {}


def _tr_ep_ready(name: str) -> bool:
    with _TR_COOLDOWN_LOCK:
        return time.monotonic() >= _TR_ENDPOINT_COOLDOWN_UNTIL.get(name, 0.0)


def _tr_ep_cooldown(name: str, sec: float = 45.0) -> None:
    with _TR_COOLDOWN_LOCK:
        _TR_ENDPOINT_COOLDOWN_UNTIL[name] = max(_TR_ENDPOINT_COOLDOWN_UNTIL.get(name, 0.0), time.monotonic() + sec)


def _tr_clients5_batch(texts: list[str]) -> list[str | None] | None:
    """Translate up to ~20 strings in a single POST request via clients5 (avoids 429 rate-limits)."""
    if not texts or not _tr_ep_ready("clients5"):
        return None
    try:
        data = urllib.parse.urlencode([("q", t) for t in texts]).encode("utf-8")
        url = "https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=en&tl=he"
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "User-Agent": _TR_UA,
                "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            },
        )
        with urllib.request.urlopen(req, timeout=7.5) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
        if not isinstance(parsed, list):
            return None
        out: list[str | None] = []
        for item in parsed:
            if isinstance(item, str):
                out.append(item.strip())
            elif isinstance(item, list) and item and isinstance(item[0], str):
                out.append(item[0].strip())
            else:
                out.append(None)
        if len(out) != len(texts):
            return None
        return out
    except urllib.error.HTTPError as exc:
        if exc.code in (429, 403):
            _tr_ep_cooldown("clients5", 45.0 if exc.code == 429 else 120.0)
        return None
    except Exception:
        return None


def _tr_single_fallback(text: str) -> str | None:
    """Single-string fallback across dict-chrome-ex and MyMemory."""
    q = urllib.parse.quote(text)
    if _tr_ep_ready("dict_chrome_ex"):
        try:
            url = f"https://translate.googleapis.com/translate_a/single?client=dict-chrome-ex&sl=en&tl=he&dt=t&q={q}"
            req = urllib.request.Request(url, headers={"User-Agent": _TR_UA})
            with urllib.request.urlopen(req, timeout=5.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            translated = "".join(str(seg[0]) for seg in (data[0] or []) if seg and seg[0]).strip()
            if translated and translated != text:
                return translated
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 403):
                _tr_ep_cooldown("dict_chrome_ex", 45.0 if exc.code == 429 else 120.0)
        except Exception:
            pass
    if len(text) <= 480 and _tr_ep_ready("mymemory"):
        try:
            url = f"https://api.mymemory.translated.net/get?q={q}&langpair=en|he"
            req = urllib.request.Request(url, headers={"User-Agent": _TR_UA})
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            translated = str(((data or {}).get("responseData") or {}).get("translatedText") or "").strip()
            if translated and translated != text and "MYMEMORY WARNING" not in translated.upper():
                return translated
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 403):
                _tr_ep_cooldown("mymemory", 60.0)
        except Exception:
            pass
    return None


def _translate_long_en_to_he(text: str) -> str | None:
    chunks: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > 1200 and cur:
            chunks.append(cur)
            cur = line
        else:
            cur += line
    if cur:
        chunks.append(cur)
    chunks = chunks[:8]
    batch_res = _tr_clients5_batch(chunks)
    if batch_res is not None and any(batch_res):
        joined = "\n".join((r if r else c) for r, c in zip(batch_res, chunks)).strip()
        if joined and _HE_CHAR_RE.search(joined):
            return joined
    out_parts: list[str] = []
    any_ok = False
    for c in chunks:
        tr = _tr_single_fallback(c)
        if tr:
            any_ok = True
            out_parts.append(tr)
        else:
            out_parts.append(c)
    return "\n".join(out_parts).strip() if any_ok else None


def _translate_batch_en_to_he(texts: list[str]) -> tuple[dict[str, str], list[str]]:
    """Batch-translate English strings to Hebrew. Returns (translated_map, failed_list)."""
    results: dict[str, str] = {}
    failed: list[str] = []
    unique_pending: list[str] = []
    seen: set[str] = set()
    long_items: list[str] = []

    for raw in texts:
        s = str(raw or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        inst = _instant_hebrew_header(s)
        if inst is not None:
            results[s] = inst
            continue
        if not _needs_hebrew_translation(s):
            results[s] = s
            continue
        if len(s) > 1200:
            long_items.append(s)
        else:
            unique_pending.append(s)

    # Chunk pending strings by count (<=20) and total chars (<=3200)
    idx = 0
    while idx < len(unique_pending):
        group: list[str] = []
        total_len = 0
        while idx < len(unique_pending) and len(group) < 20:
            cand = unique_pending[idx]
            if group and total_len + len(cand) > 3200:
                break
            group.append(cand)
            total_len += len(cand)
            idx += 1
        batch_out = _tr_clients5_batch(group)
        if batch_out is not None:
            for src, dst in zip(group, batch_out):
                if dst and (dst != src or _HE_CHAR_RE.search(dst)):
                    results[src] = dst
                else:
                    fb = _tr_single_fallback(src)
                    if fb:
                        results[src] = fb
                    else:
                        failed.append(src)
        else:
            for src in group:
                fb = _tr_single_fallback(src)
                if fb:
                    results[src] = fb
                else:
                    failed.append(src)

    for src in long_items[:4]:
        tr = _translate_long_en_to_he(src)
        if tr:
            results[src] = tr
        else:
            failed.append(src)

    return results, failed


def _translate_en_to_he(text: str) -> str:
    clean = (text or "").strip()
    if not clean:
        return ""
    res_map, _failed = _translate_batch_en_to_he([clean])
    return res_map.get(clean, clean)


_JS_FIND_PROMPT_HELPER = r"""
const _GC_FIND_PROMPT_EL = () => {
  const isExcluded = (el) => {
    if (!el) return true;
    try {
      if (el.closest && el.closest(".monaco-editor, .monaco-mouse-cursor-text, .monaco-diff-editor, [data-gc-welcome='1']")) return true;
    } catch (_) {}
    const cls = String(el.className || "");
    if (cls.includes("monaco-mouse-cursor-text") || cls.includes("ime-text-area")) return true;
    const al = String((el.getAttribute && el.getAttribute("aria-label")) || "").toLowerCase();
    if (al === "editor content" || al.includes("press alt+f1 for accessibility")) return true;
    return false;
  };
  const isUsable = (el) => {
    if (!el || isExcluded(el)) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 10) return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
    return true;
  };
  const pick = (sel) => {
    try {
      return Array.from(document.querySelectorAll(sel)).find(isUsable) || null;
    } catch (_) {
      return null;
    }
  };
  const pickHiddenSafe = (sel) => {
    try {
      return Array.from(document.querySelectorAll(sel)).find((el) => {
        if (!el || isExcluded(el)) return false;
        const cs = getComputedStyle(el);
        return cs.display !== "none" && cs.visibility !== "hidden";
      }) || null;
    } catch (_) {
      return null;
    }
  };
  return (
    pick(".input-container .prompt-textarea, .prompt-box-v2 .prompt-textarea, div.prompt-textarea[role='textbox'], ms-code-assistant-composer .prompt-textarea, ms-code-assistant-chat .prompt-textarea") ||
    pick("ms-code-assistant-composer textarea, ms-code-assistant-chat textarea, textarea[aria-label*='Make changes' i], textarea[aria-label*='Ask' i], textarea[aria-label*='Type' i], textarea[placeholder*='Make changes' i], textarea[placeholder*='Ask' i], textarea[placeholder*='Type' i]") ||
    pick("[contenteditable='plaintext-only'][role='textbox'], [contenteditable='true'][role='textbox'], [contenteditable=''][role='textbox'], [contenteditable='plaintext-only'][aria-multiline='true'], [contenteditable='true'][aria-multiline='true']") ||
    pick("textarea[placeholder], textarea") ||
    pickHiddenSafe(".input-container .prompt-textarea, .prompt-box-v2 .prompt-textarea, div.prompt-textarea[role='textbox'], ms-code-assistant-composer .prompt-textarea, ms-code-assistant-chat .prompt-textarea")
  );
};
"""


_JS_INSPECT_STATE = r"""
(() => {
  const _GC_FIND_PROMPT_EL = () => {
  const isExcluded = (el) => {
    if (!el) return true;
    try {
      if (el.closest && el.closest(".monaco-editor, .monaco-mouse-cursor-text, .monaco-diff-editor, [data-gc-welcome='1']")) return true;
    } catch (_) {}
    const cls = String(el.className || "");
    if (cls.includes("monaco-mouse-cursor-text") || cls.includes("ime-text-area")) return true;
    const al = String((el.getAttribute && el.getAttribute("aria-label")) || "").toLowerCase();
    if (al === "editor content" || al.includes("press alt+f1 for accessibility")) return true;
    return false;
  };
  const isUsable = (el) => {
    if (!el || isExcluded(el)) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 10) return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
    return true;
  };
  const pick = (sel) => {
    try {
      return Array.from(document.querySelectorAll(sel)).find(isUsable) || null;
    } catch (_) {
      return null;
    }
  };
  const pickHiddenSafe = (sel) => {
    try {
      return Array.from(document.querySelectorAll(sel)).find((el) => {
        if (!el || isExcluded(el)) return false;
        const cs = getComputedStyle(el);
        return cs.display !== "none" && cs.visibility !== "hidden";
      }) || null;
    } catch (_) {
      return null;
    }
  };
  return (
    pick(".input-container .prompt-textarea, .prompt-box-v2 .prompt-textarea, div.prompt-textarea[role='textbox'], ms-code-assistant-composer .prompt-textarea, ms-code-assistant-chat .prompt-textarea") ||
    pick("ms-code-assistant-composer textarea, ms-code-assistant-chat textarea, textarea[aria-label*='Make changes' i], textarea[aria-label*='Ask' i], textarea[aria-label*='Type' i], textarea[placeholder*='Make changes' i], textarea[placeholder*='Ask' i], textarea[placeholder*='Type' i]") ||
    pick("[contenteditable='plaintext-only'][role='textbox'], [contenteditable='true'][role='textbox'], [contenteditable=''][role='textbox'], [contenteditable='plaintext-only'][aria-multiline='true'], [contenteditable='true'][aria-multiline='true']") ||
    pick("textarea[placeholder], textarea") ||
    pickHiddenSafe(".input-container .prompt-textarea, .prompt-box-v2 .prompt-textarea, div.prompt-textarea[role='textbox'], ms-code-assistant-composer .prompt-textarea, ms-code-assistant-chat .prompt-textarea")
  );
};
  const href = String(location.href || "");
  if (href.includes("accounts.google.com") || href.includes("ServiceLogin")) {
    return {
      state: "needs_login",
      url: href,
      title: "",
      running: false,
      runningLabel: "",
      micActive: false,
      currentMode: "",
      composerDraft: "",
      pendingQuestion: null,
      messages: [],
    };
  }

  const promptEl = _GC_FIND_PROMPT_EL();

  const signInBtn = Array.from(document.querySelectorAll("button, a")).find((el) => {
    const t = (el.innerText || "").trim().toLowerCase();
    return t === "sign in" || t === "היכנס" || t === "התחבר";
  });
  if (!promptEl && signInBtn) {
    return {
      state: "needs_login",
      url: href,
      title: "",
      running: false,
      runningLabel: "",
      micActive: false,
      currentMode: "",
      composerDraft: "",
      pendingQuestion: null,
      messages: [],
    };
  }
  if (!promptEl) {
    return {
      state: "loading",
      url: href,
      title: document.title || "",
      running: false,
      runningLabel: "",
      micActive: false,
      currentMode: "",
      composerDraft: "",
      pendingQuestion: null,
      messages: [],
    };
  }

  // Locate tight composer root around promptEl
  let composerRoot = promptEl.closest(".input-container, .bottom-container") || promptEl.parentElement || document.body;
  if (composerRoot === promptEl.parentElement) {
    let cur = promptEl.parentElement;
    for (let i = 0; i < 6 && cur && cur !== document.body; i++) {
      const r = cur.getBoundingClientRect();
      if (r.height > 40 && r.height < 360 && cur.querySelectorAll("button").length >= 1) {
        composerRoot = cur;
      }
      if (r.height >= 360) break;
      cur = cur.parentElement;
    }
  }
  const compBtns = Array.from(composerRoot.querySelectorAll("button"));
  const isVisibleEl = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== "none" && cs.visibility !== "hidden" && parseFloat(cs.opacity || "1") > 0;
  };

  const stopBtn = composerRoot.querySelector("button.send-button.running, ms-run-button button.running") || compBtns.find((b) => {
    if (!isVisibleEl(b)) return false;
    if (b.closest("ms-add-media-menu, ms-mode-selector, ms-stt-button, [class*='bug'], [class*='feedback']")) return false;
    const al = (b.getAttribute("aria-label") || "").toLowerCase();
    const tt = (b.getAttribute("mattooltip") || b.getAttribute("title") || "").toLowerCase();
    const txt = (b.innerText || "").trim().toLowerCase();
    if (/bug|feedback|report/.test(al + " " + tt)) return false;
    return al === "stop" || al.includes("stop generating") || al.includes("stop response") || tt === "stop" || tt.includes("stop") || txt === "stop" || txt === "עצור" || txt === "stop_circle";
  });

  // Mic state inside composer
  const micBtn = composerRoot.querySelector("ms-stt-button button") || compBtns.find((b) => {
    const al = ((b.getAttribute("aria-label") || "") + " " + (b.getAttribute("mattooltip") || "") + " " + (b.getAttribute("title") || "") + " " + (b.innerText || "")).toLowerCase();
    return /mic|voice|dictat|record|הקלט|מיקרופון|speech/.test(al);
  });
  let micActive = false;
  if (micBtn) {
    const cls = String(micBtn.className || "").toLowerCase();
    const pressed = (micBtn.getAttribute("aria-pressed") || "").toLowerCase() === "true";
    const txt = (micBtn.innerText || "").toLowerCase();
    micActive = pressed || /active|recording|listening|puls/.test(cls) || txt.includes("mic_off") || txt.includes("graphic_eq");
  }
  const composerDraft = micActive ? String((promptEl.tagName === "TEXTAREA" || promptEl.tagName === "INPUT" ? promptEl.value : promptEl.innerText) || "").trim() : "";

  // Current Mode selector label inside composer
  let currentMode = "";
  const modeBtn = composerRoot.querySelector("ms-mode-selector button") || compBtns.find((b) => {
    if (b.closest("ms-add-media-menu, ms-stt-button")) return false;
    const al = ((b.getAttribute("aria-label") || "") + " " + (b.getAttribute("mattooltip") || "") + " " + (b.getAttribute("title") || "")).toLowerCase();
    const txt = (b.innerText || "").trim();
    if (!txt && !al) return false;
    if (/bug|feedback|mic|voice|record|add|attach|upload|send|stop|arrow_upward|שלח|עצור|הקלט/.test(al + " " + txt.toLowerCase())) return false;
    const hasArrow = txt.includes("expand_more") || txt.includes("keyboard_arrow_down") || txt.includes("▾");
    const looksLikeMode = /default|ברירת|מחדל|flash|pro|thinking|fast|mode/i.test(txt + " " + al);
    return looksLikeMode || (hasArrow && txt.length >= 2 && txt.length <= 36);
  });
  if (modeBtn) {
    currentMode = (modeBtn.innerText || "")
      .replace(/expand_more|keyboard_arrow_down|arrow_drop_down|chevron_right|▾/gi, "")
      .replace(/\s+/g, " ")
      .trim();
  }

  // Locate main chat panel container
  let chatPanel = promptEl.closest("aside, section, main") || document.body;
  let cur = promptEl.parentElement;
  for (let i = 0; i < 9 && cur && cur !== document.body; i++) {
    const r = cur.getBoundingClientRect();
    if (r.height > 320 && r.width > 240 && r.width < window.innerWidth * 0.92) {
      chatPanel = cur;
      break;
    }
    cur = cur.parentElement;
  }

  let title = "";
  const headerButtons = Array.from(chatPanel.querySelectorAll("header button, h1, h2, [data-testid*='title'], .chat-title"));
  for (const el of headerButtons) {
    const t = (el.innerText || "").trim();
    if (t && t.length > 1 && t.length < 90 && !/^(Back to start|Preview|Code|Gemini|Default|ברירת מחדל)$/i.test(t)) {
      title = t;
      break;
    }
  }
  if (!title) {
    title = (document.title || "שיחה פעילה").replace(/\s*\|\s*Google AI Studio.*$/i, "").trim();
  }

  const searchRoot = chatPanel.querySelectorAll(".turn-container .turn, ms-chat-turn, [data-turn-role], [class*='turn'], [class*='message']").length > 0
    ? chatPanel
    : document;

  const rawTurns = Array.from(
    searchRoot.querySelectorAll(".turn-container .turn, ms-chat-turn, [data-turn-role], [data-message-author-role], .chat-turn-container, .user-prompt-container, .model-prompt-container")
  );

  const noiseLineRe = /^(spark|add|chevron_right|chevron_left|expand_more|expand_less|text_compare|redo|undo|thumb_up|thumb_down|content_copy|summarize_auto|build|check|check_circle|circle|radio_button_unchecked|close|edit|code|terminal|lightbulb|play_arrow|stop|Done|In progress|Action history|Thoughts|Thinking Process|Working|Built|Gemini \d.*|Ran for .*|Thought for .*|Worked for .*|Edited \d+ files?|היסטוריית פעולות|מחשבה|מַחֲשָׁבָה|עבודה)$/i;
  const iconLigatureRe = /^(lightbulb|lightbulb_outline|terminal|code|integration_instructions|chevron_right|chevron_left|expand_more|expand_less|check|check_circle|circle|radio_button_unchecked|summarize_auto|build|spark|content_copy)$/i;

  function extractStepsFromTurn(targetNode) {
    const steps = [];
    const stepAnchorIconRe = /^(lightbulb|lightbulb_outline|terminal|code|integration_instructions)$/i;
    const thoughtContainers = Array.from(
      targetNode.querySelectorAll("ms-expandable-turn, ms-thought-chunk, mat-expansion-panel, details, [class*='thought'], [class*='action-history'], [class*='thinking']")
    );

    let hasToggleBtn = false;
    let thoughtsExpanded = false;
    let detailsAvailable = false;
    let detailsExpanded = false;
    const toggleBtns = Array.from(targetNode.querySelectorAll("button, summary, [role='button'], .mat-expansion-panel-header, .model-thought-toggle, ms-expandable-turn .header, ms-expandable-turn > .container > .header"));
    for (const tb of toggleBtns) {
      if (tb.closest("ms-console-step-plan")) continue;
      const iconText = Array.from(tb.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
        .map((ic) => (ic.innerText || "").trim().toLowerCase())
        .join(" ");
      const t = (tb.innerText || tb.getAttribute("aria-label") || "").trim();
      if (/^(show details|הצג פרטים)$/i.test(t) || (/show details|הצג פרטים/i.test(t) && t.length < 40)) {
        detailsAvailable = true;
      }
      if (/^(hide details|הסתר פרטים)$/i.test(t) || (/hide details|הסתר פרטים/i.test(t) && t.length < 40)) {
        detailsExpanded = true;
      }
      if (
        iconText.includes("summarize_auto") ||
        /action history|thoughts?|thinking|ran for|worked for|thought for|היסטוריית פעולות|מחשבה|מַחֲשָׁבָה|רץ למשך|חשב/i.test(t)
      ) {
        hasToggleBtn = true;
        const ae = tb.getAttribute("aria-expanded");
        if (ae === "true" || iconText.includes("expand_less") || iconText.includes("keyboard_arrow_down")) {
          thoughtsExpanded = true;
        }
      }
    }

    const pushStepFromSrc = (src, extraCode = "") => {
      const rawTxt = (src.innerText || "").trim();
      if (!rawTxt && !extraCode) return null;

      const iconsTxt = Array.from(src.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
        .map((ic) => (ic.innerText || "").trim().toLowerCase())
        .join(" ");

      const codeEls = Array.from(src.querySelectorAll("pre, code"));
      let codeText = extraCode || "";
      if (!codeText && codeEls.length) {
        const topCode = codeEls.filter((c) => !codeEls.some((o) => o !== c && o.contains(c)));
        codeText = topCode.map((c) => (c.innerText || "").trim()).filter(Boolean).join("\n\n").trim();
      }

      const lines = rawTxt.split(/\r?\n/).map((x) => x.trim()).filter((x) => x && !iconLigatureRe.test(x));
      if (!lines.length && !codeText) return null;

      const headerLine = lines[0] || "";
      const looksLikeRawCodeOrJson = !iconsTxt.includes("lightbulb") && /^(\{|\[|\$\s|node\s|python|C:\\|\.venv\\)/i.test(rawTxt);
      if (looksLikeRawCodeOrJson && !codeText) {
        codeText = rawTxt;
      }
      const isCmd = Boolean(
        codeText ||
        looksLikeRawCodeOrJson ||
        iconsTxt.includes("terminal") ||
        iconsTxt.includes("code") ||
        iconsTxt.includes("integration_instructions") ||
        /^(ran command|running command|run command|working|executed|edited|created|read|searched|הריץ פקודה|מריץ פקודה)/i.test(headerLine)
      );
      const kind = isCmd ? "command" : "thought";

      let bodyLines = lines.slice(1);
      if (codeText && bodyLines.length) {
        const codeSet = new Set(codeText.split(/\r?\n/).map((l) => l.trim()).filter(Boolean));
        bodyLines = bodyLines.filter((l) => !codeSet.has(l));
      }
      const body = bodyLines.join("\n").trim();
      const titleTxt = looksLikeRawCodeOrJson ? "פלט פקודה" : (headerLine || (kind === "command" ? "Ran command" : "Thought"));

      if (/^(action history|thoughts?|היסטוריית פעולות|מחשבה|מַחֲשָׁבָה)$/i.test(titleTxt) && !body && !codeText) {
        return null;
      }

      const item = {
        kind,
        title: titleTxt.slice(0, 180),
        body: body.slice(0, 4500),
        code: codeText.slice(0, 6000),
      };
      steps.push(item);
      return item;
    };

    const extractAnchorRowsInside = (scopeEl) => {
      const icons = Array.from(scopeEl.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
        .filter((ic) => !ic.closest("ms-console-step-plan") && stepAnchorIconRe.test((ic.innerText || "").trim()));
      const rowNodes = [];
      for (const ic of icons) {
        let row = ic.parentElement;
        let cur = ic.parentElement;
        for (let d = 0; d < 4 && cur && cur !== scopeEl && cur !== targetNode; d++) {
          const childAnchors = Array.from(cur.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
            .filter((x) => stepAnchorIconRe.test((x.innerText || "").trim()));
          if (childAnchors.length > 1) break;
          if ((cur.innerText || "").trim().length > 0) row = cur;
          cur = cur.parentElement;
        }
        if (row && !rowNodes.includes(row)) {
          rowNodes.push(row);
        }
      }
      return { icons, rowNodes };
    };

    // 1. Process explicit thought/expandable containers (e.g. ms-expandable-turn, mat-expansion-panel) first
    const topContainers = thoughtContainers.filter((el) => {
      return !thoughtContainers.some((other) => other !== el && other.contains(el));
    });

    for (const box of topContainers) {
      const r = box.getBoundingClientRect();
      if (box.matches("details[open]")) thoughtsExpanded = true;
      if (box.classList && (box.classList.contains("mat-expanded") || box.querySelector(".mat-expanded"))) thoughtsExpanded = true;

      const { icons: boxIcons, rowNodes: boxRows } = extractAnchorRowsInside(box);
      if (boxIcons.length >= 2 && boxRows.length >= 2) {
        thoughtsExpanded = true;
        for (const row of boxRows) {
          let extraCode = "";
          const nextEl = row.nextElementSibling;
          if (!row.querySelector("pre, code") && nextEl && (nextEl.matches("pre, code") || (nextEl.querySelector("pre, code") && !nextEl.querySelector("mat-icon")))) {
            const codeTarget = nextEl.matches("pre, code") ? nextEl : nextEl.querySelector("pre, code");
            extraCode = (codeTarget?.innerText || "").trim();
          }
          pushStepFromSrc(row, extraCode);
        }
      } else {
        const stepBlocks = Array.from(box.querySelectorAll("[class*='step'], [class*='chunk'], [class*='command'], [class*='action'], [class*='thought-item'], .mat-expansion-panel-body > div"));
        const subBlocks = stepBlocks.filter((el) => {
          if (el.getBoundingClientRect().height < 14) return false;
          return !stepBlocks.some((other) => other !== el && other.contains(el) && other.innerText.length < box.innerText.length);
        });
        const sources = subBlocks.length >= 2 ? subBlocks : [box];
        for (const src of sources) {
          const added = pushStepFromSrc(src);
          if (added && (added.body || added.code || r.height > 56)) {
            thoughtsExpanded = true;
          }
        }
      }
    }

    // 2. Also collect live anchor rows outside any topContainer (e.g. streaming turn steps)
    const outsideIcons = Array.from(targetNode.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
      .filter((ic) => !ic.closest("ms-console-step-plan") && stepAnchorIconRe.test((ic.innerText || "").trim()) && !topContainers.some((c) => c.contains(ic)));
    if (outsideIcons.length > 0) {
      const { rowNodes } = extractAnchorRowsInside(targetNode);
      const outRows = rowNodes.filter((row) => !topContainers.some((c) => c.contains(row) || row.contains(c)));
      if (outRows.length > 0) {
        thoughtsExpanded = true;
        for (const row of outRows) {
          let extraCode = "";
          const nextEl = row.nextElementSibling;
          if (!row.querySelector("pre, code") && nextEl && (nextEl.matches("pre, code") || (nextEl.querySelector("pre, code") && !nextEl.querySelector("mat-icon")))) {
            const codeTarget = nextEl.matches("pre, code") ? nextEl : nextEl.querySelector("pre, code");
            extraCode = (codeTarget?.innerText || "").trim();
          }
          pushStepFromSrc(row, extraCode);
        }
      }
    }

    // Deduplicate steps by kind+title+body prefix
    const uniq = [];
    const seen = new Set();
    for (const st of steps) {
      const k = st.kind + "|" + st.title + "|" + (st.code || st.body).slice(0, 80);
      if (seen.has(k)) continue;
      seen.add(k);
      uniq.push(st);
    }

    const hasRichDetails = uniq.some((s) => Boolean(s.body && s.body.length > 15) || Boolean(s.code));
    if (!detailsAvailable && thoughtsExpanded && hasRichDetails) {
      detailsExpanded = true;
    }
    const latestThought = uniq.length ? uniq[uniq.length - 1] : null;
    return {
      hasThoughts: hasToggleBtn || topContainers.length > 0 || outsideIcons.length > 0 || uniq.length > 0,
      thoughtsExpanded: thoughtsExpanded && uniq.length > 0,
      detailsAvailable,
      detailsExpanded,
      latestThought,
      steps: uniq.slice(0, 40),
    };
  }

  const topTurns = rawTurns.filter((node) => !rawTurns.some((other) => other !== node && other.contains(node)));
  const messages = [];
  const seenTexts = new Set();
  const errIconRe = /^(info|info_outline|error|error_outline|warning|warning_amber|report|refresh|redo|close|retry|try again|נסה שוב)$/i;

  if (topTurns.length > 0) {
    for (let idx = 0; idx < topTurns.length; idx++) {
      const node = topTurns[idx];

      const attrRole = (node.getAttribute("data-turn-role") || node.getAttribute("data-message-author-role") || "").toLowerCase();
      const cls = String(node.className || "").toLowerCase();
      const isInputTurn = Boolean(node.classList && node.classList.contains("input"));
      const hasAssistantTag = Boolean(node.querySelector("ms-console-assistant-response"));
      let role = "assistant";
      if (isInputTurn || attrRole.includes("user") || /\buser\b/.test(cls)) {
        role = "user";
      } else if (hasAssistantTag || attrRole.includes("model") || attrRole.includes("assistant") || /\b(model|assistant)\b/.test(cls)) {
        role = "assistant";
      } else if (node.querySelector('[data-testid*="user"], [aria-label*="User" i]')) {
        role = "user";
      }

      let turnError = "";
      let hasRetry = false;
      let errorContainer = null;
      if (role === "assistant") {
        const retryBtn = Array.from(node.querySelectorAll("button, [role='button']")).find((b) => {
          if (b.closest("ms-expandable-turn, ms-console-step-plan, .turn-actions, pre, code")) return false;
          if (!isVisibleEl(b)) return false;
          const t = ((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")).trim().toLowerCase();
          return /^(retry|try again|נסה שוב)$/.test(t);
        });
        if (retryBtn) {
          hasRetry = true;
          let box = retryBtn.parentElement;
          for (let d = 0; d < 4 && box && box !== node; d++) {
            const txt = (box.innerText || "").trim();
            if (txt.length > 10 && txt.length < 1200) errorContainer = box;
            if (box.matches('[class*="error" i], [class*="alert" i], [role="alert"], [class*="banner" i], [class*="quota" i], [class*="card" i], ms-error')) {
              errorContainer = box;
              break;
            }
            box = box.parentElement;
          }
          if (!errorContainer) errorContainer = retryBtn.parentElement;
        }
        if (!errorContainer) {
          const errCand = Array.from(node.querySelectorAll('[class*="error" i], [class*="quota" i], [class*="rate-limit" i], [role="alert"], ms-error, .error-card, .error-banner')).find((el) => {
            if (!isVisibleEl(el)) return false;
            if (el.closest("ms-expandable-turn, ms-console-step-plan, pre, code")) return false;
            const t = (el.innerText || "").trim();
            return t.length > 3 && t.length < 1500;
          });
          if (errCand) errorContainer = errCand;
        }
        if (errorContainer) {
          const errLines = (errorContainer.innerText || "")
            .split(/\r?\n/)
            .map((s) => s.trim())
            .filter((s) => s && !errIconRe.test(s) && !/^retry$/i.test(s));
          turnError = errLines.join(" ").replace(/\s+/g, " ").replace(/^(?:error_outline|error|info_outline|info|warning_amber|warning|report)\s+/i, "").replace(/\s+(?:retry|try again|נסה שוב)$/i, "").trim().slice(0, 1000);
        }
        if (!turnError) {
          const plainCand = Array.from(node.querySelectorAll("div, p, span")).find((el) => {
            if (!isVisibleEl(el)) return false;
            if (el.closest("ms-expandable-turn, ms-console-step-plan, .turn-header, .turn-actions, pre, code")) return false;
            if (el.children.length > 4) return false;
            const t = (el.innerText || "").trim();
            return t.length >= 10 && t.length < 600 && /(quota limits? exceeded|rate[- ]?limits?|too many requests|resource exhausted|exceeded.*quota|token limit|context length|failed to generate|model failed|an error occurred|something went wrong|internal error|permission denied|unauthenticated)/i.test(t);
          });
          if (plainCand) {
            errorContainer = plainCand;
            const errLines = (plainCand.innerText || "")
              .split(/\r?\n/)
              .map((s) => s.trim())
              .filter((s) => s && !errIconRe.test(s));
            turnError = errLines.join(" ").replace(/\s+/g, " ").replace(/^(?:error_outline|error|info_outline|info|warning_amber|warning|report)\s+/i, "").replace(/\s+(?:retry|try again|נסה שוב)$/i, "").trim().slice(0, 1000);
          }
        }
        if (!turnError && hasRetry) {
          turnError = "אירעה שגיאה בהפקת התשובה (ניתן לנסות שוב).";
        }
      }

      const targetNode = (role === "assistant" && node.querySelector("ms-console-assistant-response")) || node;
      const thoughtInfo = role === "assistant"
        ? extractStepsFromTurn(targetNode)
        : { hasThoughts: false, thoughtsExpanded: false, detailsAvailable: false, detailsExpanded: false, latestThought: null, steps: [] };

      // Extract step_plan from <ms-console-step-plan>
      const stepPlan = [];
      if (role === "assistant") {
        const planRoots = Array.from(targetNode.querySelectorAll("ms-console-step-plan"));
        const seenPlan = new Set();
        for (const pr of planRoots) {
          const candidates = Array.from(pr.querySelectorAll("li, [class*='step-item'], [class*='step-row'], [class*='plan-step'], .step, :scope > div > div, :scope > ol > *, :scope > ul > *"));
          const leafRows = candidates.filter((el) => {
            if (!el.innerText || !(el.innerText || "").trim()) return false;
            return !candidates.some((other) => other !== el && el.contains(other) && (other.innerText || "").trim().length > 2);
          });
          const rowsToScan = leafRows.length ? leafRows : Array.from(pr.children);
          for (const row of rowsToScan) {
            const iconsTxt = Array.from(row.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
              .map((ic) => (ic.innerText || "").trim().toLowerCase())
              .join(" ");
            const clsTxt = String(row.className || "").toLowerCase();
            const lines = (row.innerText || "")
              .split(/\r?\n/)
              .map((s) => s.trim())
              .filter((s) => s && !iconLigatureRe.test(s) && !/^pending$/i.test(s));
            const titleStr = lines.join(" ").replace(/\s+/g, " ").replace(/\s+(?:Done|Completed|Pending|Failed|In progress)\.?$/i, "").trim();
            if (!titleStr || titleStr.length < 2 || seenPlan.has(titleStr)) continue;
            seenPlan.add(titleStr);
            let st = "pending";
            if (/check_circle|task_alt|\bcheck\b|\bdone\b/.test(iconsTxt) || /completed|\bdone\b/.test(clsTxt)) {
              st = "done";
            } else if (/error|cancel|\bclose\b/.test(iconsTxt) || /failed|error/.test(clsTxt)) {
              st = "failed";
            } else if (
              /progress|spinner|autorenew|sync|hourglass|radio_button_checked/.test(iconsTxt) ||
              row.querySelector("mat-spinner, mat-progress-spinner, [class*='spinner'], [class*='progress']") ||
              /in[-_\s]?progress|active|running|current/.test(clsTxt) ||
              parseInt(getComputedStyle(row).fontWeight || "400", 10) >= 600
            ) {
              st = "in_progress";
            }
            stepPlan.push({ status: st, title: titleStr.slice(0, 220) });
          }
        }
      }

      // Extract user file/image attachments before cloning
      const attachments = [];
      if (role === "user") {
        const previewEls = Array.from(targetNode.querySelectorAll("ms-file-preview, [class*='file-preview'], [class*='attachment-chip'], [class*='media-preview']"));
        const topPreviews = previewEls.filter((el) => !previewEls.some((other) => other !== el && other.contains(el)));
        const seenAtt = new Set();
        const attIconRe = /^(attach_file|attachment|close|delete|cancel|image|photo|insert_drive_file|description|article|draft|code|html|javascript|picture_as_pdf|folder|upload_file|download|visibility|open_in_new)$/i;
        for (const pv of topPreviews) {
          const imgEl = pv.querySelector("img");
          const nameCandidates = Array.from(pv.querySelectorAll("[class*='name'], [class*='title'], [class*='label'], span, a, p, div"))
            .filter((el) => !el.closest("mat-icon, .material-icons, .material-symbols-outlined") && !el.matches("mat-icon, .material-icons, .material-symbols-outlined"));
          let rawName = "";
          for (const cand of nameCandidates) {
            const t = (cand.innerText || "").trim();
            if (!t || attIconRe.test(t) || t.includes("\n")) continue;
            rawName = t;
            break;
          }
          if (!rawName && imgEl) rawName = (imgEl.getAttribute("alt") || "").trim();
          if (!rawName) {
            const ls = (pv.innerText || "").split(/\r?\n/).map((s) => s.trim()).filter((s) => s && !attIconRe.test(s));
            rawName = ls[0] || "";
          }
          rawName = rawName.trim().slice(0, 120);
          if (!rawName && imgEl) rawName = "image.png";
          if (!rawName || seenAtt.has(rawName)) continue;
          seenAtt.add(rawName);
          const isImg = Boolean(imgEl) || /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(rawName);
          attachments.push({ name: rawName, kind: isImg ? "image" : "file" });
        }
      }

      if (errorContainer && targetNode.contains(errorContainer)) {
        errorContainer.setAttribute("data-gc-err-node", "1");
      }
      const clone = targetNode.cloneNode(true);
      if (errorContainer && targetNode.contains(errorContainer)) {
        errorContainer.removeAttribute("data-gc-err-node");
      }
      clone.querySelectorAll('[data-gc-err-node="1"]').forEach((x) => x.remove());
      if (role === "user") {
        clone.querySelectorAll("ms-file-preview, [class*='file-preview'], [class*='attachment-chip'], [class*='media-preview']").forEach((x) => x.remove());
      }
      // Remove AI Studio live/expanded action-history & thought step blocks anchored by mat-icon
      Array.from(clone.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined")).forEach((ic) => {
        const icTxt = (ic.innerText || "").trim().toLowerCase();
        if (/^(summarize_auto|lightbulb|lightbulb_outline|terminal|integration_instructions)$/.test(icTxt)) {
          let row = ic.parentElement;
          let cur = ic.parentElement;
          for (let d = 0; d < 4 && cur && cur !== clone; d++) {
            const sibs = Array.from(cur.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
              .filter((x) => /^(lightbulb|lightbulb_outline|terminal|integration_instructions)$/.test((x.innerText || "").trim().toLowerCase()));
            if (sibs.length > 1) break;
            row = cur;
            cur = cur.parentElement;
          }
          if (row && row !== clone) {
            const nx = row.nextElementSibling;
            if (nx && (nx.matches("pre") || (nx.querySelector("pre, code") && !nx.querySelector("mat-icon") && (nx.innerText || "").length < 6500))) {
              if (icTxt === "terminal" || icTxt === "integration_instructions") nx.remove();
            }
            row.remove();
          }
        }
      });
      clone.querySelectorAll(
        "button, mat-icon, .material-symbols-outlined, .material-icons, svg, [role='toolbar'], .turn-header, .turn-actions, .turn-footer, .model-thought-toggle, ms-expandable-turn, ms-console-step-plan, mat-expansion-panel, details, ms-thought-chunk, [class*='thought'], [class*='action-history'], [class*='thinking']"
      ).forEach((x) => x.remove());

      const BT = String.fromCharCode(96);
      const FENCE = BT + BT + BT;
      const nodeToMd = (el, inPre = false) => {
        if (!el) return "";
        if (el.nodeType === 3) {
          const v = el.nodeValue || "";
          return inPre ? v : v.replace(/[\t\r\n ]+/g, " ");
        }
        if (el.nodeType !== 1) return "";
        const tag = (el.tagName || "").toUpperCase();
        if (tag === "STYLE" || tag === "SCRIPT" || tag === "NOSCRIPT" || tag === "TEMPLATE") return "";
        if (tag === "BR") return "\n";
        if (tag === "HR") return "\n\n---\n\n";
        if (tag === "PRE") {
          const codeNode = el.querySelector("code") || el;
          const rawCode = (codeNode.textContent || "").replace(/^\n+|\n+$/g, "");
          return rawCode ? "\n\n" + FENCE + "\n" + rawCode + "\n" + FENCE + "\n\n" : "";
        }
        const kids = Array.from(el.childNodes).map((c) => nodeToMd(c, inPre)).join("");
        if (tag === "CODE") {
          const t = (el.textContent || "").trim();
          return t ? BT + t + BT : "";
        }
        if (tag === "STRONG" || tag === "B") {
          const t = kids.trim();
          if (!t) return "";
          const lead = /^\s/.test(kids) ? " " : "";
          const tail = /\s$/.test(kids) ? " " : "";
          return lead + "**" + t + "**" + tail;
        }
        if (tag === "EM" || tag === "I") {
          const t = kids.trim();
          if (!t) return "";
          const lead = /^\s/.test(kids) ? " " : "";
          const tail = /\s$/.test(kids) ? " " : "";
          return lead + "*" + t + "*" + tail;
        }
        if (/^H[1-4]$/.test(tag)) {
          const t = kids.trim();
          return t ? "\n\n" + "#".repeat(Number(tag[1])) + " " + t + "\n\n" : "";
        }
        if (tag === "LI") {
          const t = kids.replace(/^\n+|\n+$/g, "").trim();
          if (!t) return "";
          const par = el.parentElement;
          if (par && par.tagName === "OL") {
            const idx = Array.from(par.children).filter((c) => c.tagName === "LI").indexOf(el) + 1;
            return "\n" + idx + ". " + t.replace(/\n{2,}/g, "\n  ");
          }
          return "\n- " + t.replace(/\n{2,}/g, "\n  ");
        }
        if (tag === "UL" || tag === "OL") {
          return kids.trim() ? "\n" + kids.trim() + "\n\n" : "";
        }
        if (tag === "BLOCKQUOTE") {
          const t = kids.trim();
          return t ? "\n\n> " + t.replace(/\n+/g, "\n> ") + "\n\n" : "";
        }
        if (tag === "P" || tag === "SECTION" || tag === "ARTICLE" || tag === "TR") {
          const t = kids.trim();
          return t ? "\n\n" + t + "\n\n" : "";
        }
        if (tag === "DIV" || tag === "MS-TEXT-CHUNK" || tag === "MS-CNL-CHUNK") {
          const t = kids.trim();
          return t ? "\n" + t + "\n" : "";
        }
        return kids;
      };
      const mdRaw = nodeToMd(clone, false);
      const rawLines = (mdRaw || clone.innerText || "").split(/\r?\n/).map((l) => l.trimEnd());
      const cleanLines = rawLines.filter((l) => {
        const t = l.trim();
        if (!t) return true;
        return !noiseLineRe.test(t);
      });
      const text = cleanLines
        .join("\n")
        .trim()
        .replace(/^(?:chevron_right\s*)?Here are key actions taken for the app:[\s\S]*?(?:build\s*)?Built\s*/i, "")
        .replace(/^(?:summarize_auto\s*)?(?:Action history|היסטוריית פעולות)[^\n]*\n?/i, "")
        .replace(/\n{3,}/g, "\n\n")
        .trim();

      let cleanDisplayText = text;
      if (role === "user" && cleanDisplayText) {
        const refRe = /\[קובץ מצורף מהמחשב:\s*([^\]]+)\]/g;
        let rm;
        while ((rm = refRe.exec(cleanDisplayText)) !== null) {
          const p = (rm[1] || "").trim();
          const fname = p.split(/[\\/]/).pop() || p;
          if (fname && !attachments.some((a) => a.name === fname)) {
            const isImg = /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(fname);
            attachments.push({ name: fname, kind: isImg ? "image" : "file", path: p });
          }
        }
        cleanDisplayText = cleanDisplayText.replace(refRe, "").replace(/\n{3,}/g, "\n\n").trim();
      }

      if (!cleanDisplayText && !attachments.length && !stepPlan.length && !thoughtInfo.steps.length && !thoughtInfo.hasThoughts && !turnError) continue;

      const sig = role + ":" + idx + ":" + (cleanDisplayText || turnError || thoughtInfo.steps.map((s) => s.title).join(",")).slice(0, 60);
      if (seenTexts.has(sig)) continue;
      seenTexts.add(sig);

      messages.push({
        id: "m_" + idx,
        turnIndex: idx,
        role,
        text: cleanDisplayText,
        error: turnError,
        has_retry: hasRetry,
        attachments,
        step_plan: stepPlan,
        has_thoughts: thoughtInfo.hasThoughts,
        thoughts_expanded: thoughtInfo.thoughtsExpanded,
        details_available: thoughtInfo.detailsAvailable,
        details_expanded: thoughtInfo.detailsExpanded,
        latest_thought: thoughtInfo.latestThought,
        steps: thoughtInfo.steps,
      });
    }
  } else {
    const promptTop = promptEl.getBoundingClientRect().top;
    const candidates = Array.from(chatPanel.querySelectorAll("div, article")).filter((el) => {
      const r = el.getBoundingClientRect();
      if (r.height < 18 || r.bottom > promptTop - 4 || r.top < 40) return false;
      if (el.querySelector("textarea, input")) return false;
      const t = (el.innerText || "").trim();
      return t.length > 0 && el.children.length <= 4;
    });
    for (let i = 0; i < candidates.length; i++) {
      const el = candidates[i];
      if (candidates.some((other) => other !== el && other.contains(el))) continue;
      const t = (el.innerText || "").trim();
      if (!t || /^(Gemini|Running|Default|ברירת מחדל)$/i.test(t)) continue;
      const st = getComputedStyle(el);
      const isRightOrUser = st.alignSelf === "flex-end" || String(el.className || "").toLowerCase().includes("user");
      messages.push({ id: "fb_" + i, turnIndex: i, role: isRightOrUser ? "user" : "assistant", text: t, has_thoughts: false, thoughts_expanded: false, steps: [] });
    }
  }

  // Detect active ask_question interactive dialog / card (strictly excluding Submit Bug / Feedback)
  let pendingQuestion = null;
  const dialogRoots = Array.from(
    document.querySelectorAll("mat-dialog-container, [role='dialog'], .cdk-overlay-pane, [class*='ask-question'], [class*='question-card'], [class*='clarif']")
  );
  for (const dlg of dialogRoots) {
    const r = dlg.getBoundingClientRect();
    if (r.width < 160 || r.height < 80) continue;
    const fullTxt = (dlg.innerText || "").trim();
    if (!fullTxt) continue;
    if (/submit bug|send feedback|tell us what went wrong|privacy policy|terms of service|שלח באג|משוב/i.test(fullTxt)) continue;

    const optionEls = Array.from(dlg.querySelectorAll("[role='radio'], [role='checkbox'], input[type='radio'], input[type='checkbox'], label, [class*='option']")).filter((el) => {
      const er = el.getBoundingClientRect();
      return er.height >= 16 && er.width >= 40 && (el.innerText || "").trim().length > 0;
    });
    const topOptions = optionEls.filter((el) => !optionEls.some((o) => o !== el && o.contains(el)));
    const submitBtn = Array.from(dlg.querySelectorAll("button")).find((b) => /submit|send|confirm|next|continue|שלח|אשר|המשך/i.test((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")));
    const skipBtn = Array.from(dlg.querySelectorAll("button")).find((b) => /skip|dismiss|cancel|דלג|בטל/i.test((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")));

    if (topOptions.length >= 2 && (submitBtn || skipBtn)) {
      const heading = dlg.querySelector("h1, h2, h3, h4, [class*='question'], [class*='title'], p");
      const qText = (heading ? heading.innerText : fullTxt.split(/\r?\n/)[0] || "").trim();
      const hasMulti = Boolean(dlg.querySelector("[role='checkbox'], input[type='checkbox']"));
      const otherInput = dlg.querySelector("input[type='text'], textarea");
      const opts = topOptions.map((el, i) => {
        const lbl = (el.innerText || "").trim().replace(/\s+/g, " ");
        const inp = el.querySelector("input");
        const sel = Boolean(
          el.getAttribute("aria-checked") === "true" ||
          (inp && inp.checked) ||
          /selected|active|checked/i.test(String(el.className || ""))
        );
        return { index: i, label: lbl, selected: sel };
      }).filter((o) => o.label && o.label !== qText);

      if (opts.length >= 1 && qText) {
        pendingQuestion = {
          active: true,
          id: qText.slice(0, 60) + ":" + opts.length,
          question: qText,
          multi: hasMulti,
          hasOther: Boolean(otherInput),
          options: opts,
          submitLabel: submitBtn ? (submitBtn.innerText || "שלח").trim() : "שלח",
          skipLabel: skipBtn ? (skipBtn.innerText || "דלג").trim() : "",
        };
        break;
      }
    }
  }

  let chatError = "";
  const lastMsg = messages.length ? messages[messages.length - 1] : null;
  if (lastMsg && lastMsg.role === "assistant" && lastMsg.error) {
    chatError = lastMsg.error;
  } else {
    const alertEl = Array.from(document.querySelectorAll('mat-snack-bar-container, simple-snack-bar, [role="alert"], [class*="error-banner" i]')).find((el) => {
      if (!isVisibleEl(el)) return false;
      const t = (el.innerText || "").trim();
      return t.length >= 8 && t.length < 500 && /(quota|rate[- ]?limit|token|resource exhausted|exceeded|error|failed|wrong|נכשל|שגיאה|טוקנים|מגבלת)/i.test(t);
    });
    if (alertEl) {
      chatError = (alertEl.innerText || "").replace(/\b(close|dismiss|retry|נסה שוב)\b/gi, "").replace(/\s+/g, " ").trim().slice(0, 800);
    }
  }

  let runningLabel = "";
  const lastDomTurn = topTurns.length ? topTurns[topTurns.length - 1] : null;
  const lastTurnHeaderTxt = lastDomTurn ? ((lastDomTurn.querySelector(".turn-header")?.innerText || "").trim()) : "";
  const lastTurnFinishedOrErrored = Boolean(
    lastMsg &&
    lastMsg.role === "assistant" &&
    (lastMsg.error || lastMsg.has_retry || /\b(ran|worked|thought)\s+for\b/i.test(lastTurnHeaderTxt))
  );
  const lastTurnHasErr = Boolean(lastMsg && lastMsg.role === "assistant" && (lastMsg.error || lastMsg.has_retry));

  if ((!lastTurnFinishedOrErrored && !chatError) || stopBtn) {
    const statusScope = (lastDomTurn && lastMsg && lastMsg.role === "assistant") ? lastDomTurn : chatPanel;
    const bodyWalker = Array.from(statusScope.querySelectorAll("span, div, button")).find((el) => {
      if (!isVisibleEl(el)) return false;
      if (el.children.length > 2) return false;
      if (el.closest("pre, code, .user-prompt-container, [data-turn-role='user'], .turn.input")) return false;
      const parentTurn = el.closest(".turn, ms-chat-turn");
      if (parentTurn && lastDomTurn && parentTurn !== lastDomTurn) return false;
      const t = (el.innerText || "").trim();
      return /^Running(\s+for\s+.*)?$/i.test(t) || /^Thinking(\s+for\s+.*)?$/i.test(t) || /^רץ כבר/.test(t);
    });
    if (bodyWalker) {
      runningLabel = (bodyWalker.innerText || "").trim();
    }
  }
  const running = Boolean(stopBtn || (runningLabel && !lastTurnFinishedOrErrored && !lastTurnHasErr));
  if (!running) runningLabel = "";

  return {
    state: running ? "running" : "ready",
    url: href,
    title,
    running,
    runningLabel,
    chatError,
    micActive,
    currentMode,
    composerDraft,
    pendingQuestion,
    messages: messages.slice(-60),
  };
})()
"""


_JS_FIND_PLUS_AND_OPEN = r"""
(() => {
  const openMenu = Array.from(document.querySelectorAll(".cdk-overlay-container .mat-mdc-menu-panel.chat-trajectory-menu, .cdk-overlay-container [role='menu']"))
    .find((p) => {
      const r = p.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
      const txt = (p.innerText || "").toLowerCase();
      return p.classList.contains("chat-trajectory-menu") || txt.includes("start new chat") || txt.includes("שיחה חדשה");
    });
  if (openMenu) return { ok: true, alreadyOpen: true };

  const isPlusOrHistBtn = (b) => {
    if (!b || b.closest("ms-code-assistant-composer, ms-add-media-menu, [class*='composer'], [class*='prompt-input']")) return false;
    const al = (b.getAttribute("aria-label") || "").toLowerCase();
    const tt = (b.getAttribute("mattooltip") || b.getAttribute("title") || "").toLowerCase();
    const txt = (b.innerText || "").trim().toLowerCase();
    return (
      al.includes("new chat") || al.includes("history") || al.includes("conversations") || al.includes("chat list") ||
      tt.includes("new chat") || tt.includes("history") || tt.includes("conversations") ||
      txt === "+" || txt === "add" || txt === "history" || txt === "add_comment"
    );
  };
  const headerBtns = Array.from(document.querySelectorAll("ms-code-assistant-chat .header button, ms-code-assistant-chat header button"));
  let plusBtn = headerBtns.find(isPlusOrHistBtn);
  if (!plusBtn) {
    const btns = Array.from(document.querySelectorAll("ms-code-assistant-chat button, button"));
    plusBtn = btns.find((b) => {
      const rect = b.getBoundingClientRect();
      return rect.top < 170 && isPlusOrHistBtn(b);
    });
  }
  if (!plusBtn) return { ok: false, error: "לא נמצא כפתור פתיחת שיחה/היסטוריה בדף" };
  if (plusBtn.disabled || plusBtn.getAttribute("aria-disabled") === "true") {
    return { ok: false, busy: true, error: "הצ׳אט פעיל כעת — נסה שוב בסיום התגובה" };
  }
  const hdr = plusBtn.closest(".header, ms-code-assistant-chat > .container > .header");
  if (hdr) {
    hdr.style.setProperty("pointer-events", "auto", "important");
    hdr.style.setProperty("visibility", "visible", "important");
  }
  plusBtn.style.setProperty("pointer-events", "auto", "important");
  plusBtn.click();
  if (hdr) {
    hdr.style.removeProperty("pointer-events");
    hdr.style.removeProperty("visibility");
  }
  plusBtn.style.removeProperty("pointer-events");
  return { ok: true };
})()
"""


_JS_READ_MENU_ITEMS = r"""
(() => {
  const traj = Array.from(document.querySelectorAll(".cdk-overlay-container .mat-mdc-menu-panel.chat-trajectory-menu"))
    .find((p) => p.getBoundingClientRect().width > 0 && p.getBoundingClientRect().height > 0);
  const panes = Array.from(document.querySelectorAll(".cdk-overlay-container .cdk-overlay-pane, [role='menu'], .mat-mdc-menu-panel, [role='dialog']"))
    .filter((p) => {
      if (p.closest(".files-grid") || p.querySelector(".files-grid, mat-tooltip-component, .mat-mdc-tooltip")) return false;
      const r = p.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
      const itemsCount = p.querySelectorAll("[role='menuitem'], [role='menuitemradio'], [role='menuitemcheckbox'], [role='option'], mat-option, button, a").length;
      return itemsCount > 0 && (p.innerText || "").trim().length > 0;
    });
  const topPanes = panes.filter((p) => !panes.some((o) => o !== p && p.contains(o)));
  const pane = traj || (topPanes.length ? topPanes[topPanes.length - 1] : null);
  if (!pane) return { ok: false, items: [] };
  const raw = Array.from(pane.querySelectorAll("[role='menuitem'], [role='menuitemradio'], [role='menuitemcheckbox'], [role='option'], mat-option, button, a"));
  const items = [];
  const seen = new Set();
  let activeTitle = "";
  raw.forEach((el, idx) => {
    if (el.tagName === "BUTTON" && el.parentElement && el.parentElement.closest("[role='menuitem'], [role='menuitemradio'], [role='menuitemcheckbox'], [role='option'], mat-option")) return;
    const iconSet = new Set(
      Array.from(el.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
        .map((ic) => (ic.innerText || ic.textContent || "").trim().toLowerCase())
        .filter(Boolean)
    );
    const rawLines = (el.innerText || "").trim().split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const lines = rawLines.filter((s) => !iconSet.has(s.toLowerCase()) && !/^(check|done|chat_bubble_outline|add|edit|delete|more_vert|close)$/i.test(s));
    if (!lines.length) return;
    const title = lines[0];
    if (!title || seen.has(title)) return;
    seen.add(title);
    const date = lines.slice(1).join(" • ");
    const isNew = /^start new chat$/i.test(title) || title === "שיחה חדשה";
    const cls = String(el.className || "").toLowerCase();
    const iconTxt = Array.from(iconSet).join(" ");
    const isActive = !isNew && (
      el.getAttribute("aria-selected") === "true" ||
      el.getAttribute("aria-checked") === "true" ||
      el.getAttribute("aria-current") === "true" ||
      /\b(active|selected|current)\b/.test(cls) ||
      /\b(check|done)\b/.test(iconTxt)
    );
    if (isActive && !activeTitle) activeTitle = title;
    items.push({ index: idx, title, date, isNew, isActive });
  });
  return { ok: true, items, activeTitle };
})()
"""


_JS_CLOSE_MENU = r"""
(() => {
  document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
  const backdrop = document.querySelector(".cdk-overlay-backdrop");
  if (backdrop) backdrop.click();
  return true;
})()
"""


def _js_click_menu_item(target_title: str | None = None, pick_new: bool = False) -> str:
    title_json = json.dumps(target_title or "")
    pick_new_js = "true" if pick_new else "false"
    return f"""
(() => {{
  const targetTitle = {title_json};
  const pickNew = {pick_new_js};
  const traj = Array.from(document.querySelectorAll(".cdk-overlay-container .mat-mdc-menu-panel.chat-trajectory-menu"))
    .find((p) => p.getBoundingClientRect().width > 0 && p.getBoundingClientRect().height > 0);
  const panes = Array.from(document.querySelectorAll(".cdk-overlay-container .cdk-overlay-pane, [role='menu'], .mat-mdc-menu-panel, [role='dialog']"))
    .filter((p) => {{
      if (p.closest(".files-grid") || p.querySelector(".files-grid, mat-tooltip-component, .mat-mdc-tooltip")) return false;
      const r = p.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
      const cnt = p.querySelectorAll("[role='menuitem'], [role='menuitemradio'], [role='menuitemcheckbox'], [role='option'], mat-option, button, a").length;
      return cnt > 0 && (p.innerText || "").trim().length > 0;
    }});
  const topPanes = panes.filter((p) => !panes.some((o) => o !== p && p.contains(o)));
  const pane = traj || (topPanes.length ? topPanes[topPanes.length - 1] : null);
  if (!pane) return {{ ok: false, error: "התפריט בדף לא נפתח" }};
  const raw = Array.from(pane.querySelectorAll("[role='menuitem'], [role='menuitemradio'], [role='menuitemcheckbox'], [role='option'], mat-option, button, a"))
    .filter((el) => !(el.tagName === "BUTTON" && el.parentElement && el.parentElement.closest("[role='menuitem'], [role='menuitemradio'], [role='menuitemcheckbox'], [role='option'], mat-option")));
  const cleanLines = (el) => {{
    const iconSet = new Set(
      Array.from(el.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
        .map((ic) => (ic.innerText || ic.textContent || "").trim().toLowerCase())
        .filter(Boolean)
    );
    const rawLines = (el.innerText || el.textContent || "").trim().split(/\\r?\\n/).map((s) => s.trim()).filter(Boolean);
    return rawLines.filter((s) => !iconSet.has(s.toLowerCase()) && !/^(check|done|chat_bubble_outline|add|edit|delete|more_vert|close)$/i.test(s));
  }};
  const norm = (s) => String(s || "")
    .replace(/[\\u200e\\u200f\\u202a-\\u202e\\u2066-\\u2069]/g, "")
    .replace(/[…]+|\\.{3,}$/g, "")
    .replace(/\\s+/g, " ")
    .trim()
    .toLowerCase();
  const loose = (s) => norm(s)
    .replace(/[\"\x27\\x60“”„׳״\\\\\\/:;,.!?()\\[\\]{{}}…\\-–—]+/g, " ")
    .replace(/\\s+/g, " ")
    .trim();
  let match = null;
  if (pickNew) {{
    match = raw.find((el) => {{
      const t = norm(cleanLines(el)[0] || el.innerText || "");
      return t.startsWith("start new chat") || t.includes("שיחה חדשה");
    }}) || raw[0];
  }} else {{
    const wantTrim = targetTitle.trim();
    const wantLow = wantTrim.toLowerCase();
    const wantNorm = norm(wantTrim);
    const wantLoose = loose(wantTrim);
    const wantPrefix40 = wantNorm.length >= 16 ? wantNorm.slice(0, 40) : "";
    const wantPrefix14 = wantNorm.length >= 10 ? wantNorm.slice(0, 14) : "";
    const wantLoosePre = wantLoose.length >= 10 ? wantLoose.slice(0, 24) : "";
    const candList = raw.map((el) => {{
      const lines = cleanLines(el);
      const t0 = lines[0] || "";
      const noDateLines = lines.length > 1 ? lines.slice(0, -1) : lines;
      const noDateStr = noDateLines.join(" ");
      const fullClean = lines.join(" ");
      return {{
        el,
        t0,
        t0Low: t0.toLowerCase(),
        norm0: norm(t0),
        normNoDate: norm(noDateStr),
        normFull: norm(fullClean || el.innerText || ""),
        normTc: norm(el.textContent || ""),
        loose0: loose(t0),
        looseNoDate: loose(noDateStr)
      }};
    }}).filter((c) => {{
      if (!c.norm0 && !c.normFull && !c.normTc) return false;
      return !(c.norm0.startsWith("start new chat") || c.norm0.includes("שיחה חדשה"));
    }});
    let hit =
      candList.find((c) => c.t0 === wantTrim) ||
      candList.find((c) => c.t0Low === wantLow) ||
      candList.find((c) => c.norm0 === wantNorm || (c.normNoDate && c.normNoDate === wantNorm)) ||
      candList.find((c) => c.norm0 && wantNorm && (c.norm0.includes(wantNorm) || (c.norm0.length >= 8 && wantNorm.includes(c.norm0)))) ||
      candList.find((c) => c.normNoDate && wantNorm && (c.normNoDate.includes(wantNorm) || (c.normNoDate.length >= 8 && wantNorm.includes(c.normNoDate)))) ||
      (wantPrefix40 ? candList.find((c) => c.norm0.startsWith(wantPrefix40) || c.normNoDate.includes(wantPrefix40) || c.normTc.includes(wantPrefix40)) : null) ||
      (wantPrefix14 ? candList.find((c) => c.norm0.startsWith(wantPrefix14) || c.normNoDate.startsWith(wantPrefix14)) : null) ||
      candList.find((c) => c.loose0 && wantLoose && (c.loose0 === wantLoose || c.loose0.includes(wantLoose) || (c.loose0.length >= 8 && wantLoose.includes(c.loose0)))) ||
      (wantLoosePre ? candList.find((c) => c.loose0.startsWith(wantLoosePre) || c.looseNoDate.includes(wantLoosePre)) : null) ||
      candList.find((c) => c.normFull && wantNorm && (c.normFull.includes(wantNorm) || (c.normFull.length >= 12 && wantNorm.includes(c.normFull))));
    if (!hit && wantLoose) {{
      const words = wantLoose.split(" ").filter((w) => w.length >= 3).slice(0, 8);
      if (words.length >= 2) {{
        let bestScore = 0;
        for (const c of candList) {{
          const hay = c.looseNoDate || c.loose0 || c.normTc;
          if (!hay) continue;
          let sc = 0;
          for (const w of words) {{
            if (hay.includes(w)) sc++;
          }}
          if (sc >= Math.min(3, words.length) && sc > bestScore) {{
            bestScore = sc;
            hit = c;
          }}
        }}
      }}
    }}
    match = hit ? hit.el : null;
  }}
  if (!match) return {{ ok: false, error: "השיחה המבוקשת לא נמצאה ברשימה" }};
  try {{ match.scrollIntoView({{ block: "nearest" }}); }} catch (_) {{}}
  match.click();
  return {{ ok: true }};
}})()
"""


def _js_fill_prompt(text: str) -> str:
    payload = json.dumps(text)
    return (
        r"""
(() => {
  const msg = __PAYLOAD__;
  __FIND_PROMPT_HELPER__
  const el = _GC_FIND_PROMPT_EL();
  if (!el) return { ok: false, error: "תיבת הכתיבה בדף לא נמצאה עדיין" };

  const isTextarea = el.tagName === "TEXTAREA" || el.tagName === "INPUT";
  const getVal = () => String((isTextarea ? el.value : (el.innerText || el.textContent)) || "");

  el.focus();
  if (isTextarea) {
    const proto = el.tagName === "INPUT" ? window.HTMLInputElement.prototype : window.HTMLTextAreaElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) setter.call(el, msg);
    else el.value = msg;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  } else {
    try {
      const sel = window.getSelection();
      if (sel) {
        const range = document.createRange();
        range.selectNodeContents(el);
        sel.removeAllRanges();
        sel.addRange(range);
      }
      if (document.execCommand) {
        document.execCommand("selectAll", false, null);
        document.execCommand("insertText", false, msg);
      }
    } catch (_) {}
    if (!getVal().trim()) {
      el.textContent = msg;
      try {
        el.dispatchEvent(new InputEvent("beforeinput", { bubbles: true, cancelable: true, data: msg, inputType: "insertText" }));
      } catch (_) {}
      try {
        el.dispatchEvent(new InputEvent("input", { bubbles: true, data: msg, inputType: "insertText" }));
      } catch (_) {
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
  }

  const inserted = getVal();
  if (!inserted.trim()) {
    return { ok: false, error: "לא ניתן היה להזין טקסט בתיבת הצ׳אט בדף" };
  }
  return {
    ok: true,
    tag: el.tagName,
    cls: String(el.className || "").slice(0, 80),
    isContentEditable: Boolean(el.isContentEditable),
    insertedLen: inserted.trim().length,
  };
})()
"""
        .replace("__FIND_PROMPT_HELPER__", _JS_FIND_PROMPT_HELPER)
        .replace("__PAYLOAD__", payload)
    )


_JS_CLICK_SEND_BUTTON = r"""
(() => {
  __FIND_PROMPT_HELPER__
  const el = _GC_FIND_PROMPT_EL();
  if (!el) return { ok: false, error: "תיבת הכתיבה בדף לא נמצאה בעת השליחה" };

  let composerRoot = el.closest(".input-container, .prompt-box-v2, .bottom-container") || el.parentElement || document.body;
  if (composerRoot === el.parentElement) {
    let cur = el.parentElement;
    for (let i = 0; i < 6 && cur && cur !== document.body; i++) {
      const r = cur.getBoundingClientRect();
      if (r.height > 40 && r.height < 360 && cur.querySelectorAll("button").length >= 1) {
        composerRoot = cur;
      }
      if (r.height >= 360) break;
      cur = cur.parentElement;
    }
  }

  const isEnabled = (b) => b && !b.disabled && b.getAttribute("aria-disabled") !== "true";
  const badRe = /bug|feedback|report|mic|voice|record|dictat|הקלט|מיקרופון|add|attach|upload|default|ברירת|מחדל|expand_more|keyboard_arrow_down|thumb|copy|redo|undo|stop|עצור/i;
  const er = el.getBoundingClientRect();

  const exactSend = composerRoot.querySelector("button.send-button:not(.running), ms-run-button button:not(.running)");
  if (exactSend && isEnabled(exactSend)) {
    exactSend.click();
    return { ok: true, clicked: true, via: "exact_send" };
  }

  const runArrowSend = Array.from(composerRoot.querySelectorAll("button.send-button, ms-run-button button")).find((b) => {
    if (!isEnabled(b)) return false;
    const txt = (b.innerText || "").toLowerCase();
    return txt.includes("arrow_upward");
  });
  if (runArrowSend) {
    runArrowSend.click();
    return { ok: true, clicked: true, via: "arrow_send" };
  }

  if (exactSend && !isEnabled(exactSend)) {
    return { ok: false, waiting: true, reason: "send_disabled" };
  }

  const localBtns = Array.from(composerRoot.querySelectorAll(".buttons-row button, ms-run-button button, button"));
  const candidates = localBtns.filter((b) => {
    if (b.closest("ms-add-media-menu, ms-mode-selector, ms-stt-button, [class*='bug'], [class*='feedback']")) return false;
    if (!isEnabled(b)) return false;
    const r = b.getBoundingClientRect();
    if (r.width < 16 || r.height < 16) return false;
    const meta = ((b.getAttribute("aria-label") || "") + " " + (b.getAttribute("mattooltip") || "") + " " + (b.getAttribute("title") || "") + " " + (b.innerText || "")).trim();
    if (badRe.test(meta)) return false;
    return true;
  });
  const btn =
    candidates.find((b) => {
      const meta = ((b.getAttribute("aria-label") || "") + " " + (b.getAttribute("mattooltip") || "") + " " + (b.getAttribute("title") || "") + " " + (b.innerText || "")).toLowerCase();
      return meta.includes("arrow_upward") || meta.includes("send") || meta.includes("שלח") || meta.includes("submit") || meta.includes("run") || b.getAttribute("type") === "submit";
    }) ||
    candidates.find((b) => {
      const r = b.getBoundingClientRect();
      return Math.abs(r.top - er.top) < 160 && Boolean(b.querySelector("svg, mat-icon"));
    });

  if (btn) {
    btn.click();
    return { ok: true, clicked: true, via: "candidate" };
  }
  return { ok: false, waiting: true, reason: "send_not_ready" };
})()
""".replace("__FIND_PROMPT_HELPER__", _JS_FIND_PROMPT_HELPER)


_JS_PRESS_ENTER_PROMPT = r"""
(() => {
  __FIND_PROMPT_HELPER__
  const el = _GC_FIND_PROMPT_EL();
  if (!el) return { ok: false };
  el.focus();
  el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
  el.dispatchEvent(new KeyboardEvent("keypress", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
  el.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
  return { ok: true };
})()
""".replace("__FIND_PROMPT_HELPER__", _JS_FIND_PROMPT_HELPER)


_JS_CHECK_SEND_STATUS = r"""
(() => {
  __FIND_PROMPT_HELPER__
  const el = _GC_FIND_PROMPT_EL();
  if (!el) return { ok: false, draftLen: -1, running: false };
  const isTextarea = el.tagName === "TEXTAREA" || el.tagName === "INPUT";
  const draftLen = String((isTextarea ? el.value : (el.innerText || el.textContent)) || "").trim().length;
  const composerRoot = el.closest(".input-container, .prompt-box-v2, .bottom-container") || document;
  const running = Boolean(composerRoot.querySelector("button.send-button.running, ms-run-button button.running"));
  const sendBtn = composerRoot.querySelector("button.send-button:not(.running), ms-run-button button:not(.running)");
  const sendAriaDisabled = sendBtn ? (sendBtn.getAttribute("aria-disabled") || "") : "";
  return { ok: true, draftLen, running, sendAriaDisabled };
})()
""".replace("__FIND_PROMPT_HELPER__", _JS_FIND_PROMPT_HELPER)


def _js_send_prompt(text: str) -> str:
    return _js_fill_prompt(text)


_JS_STOP_RUNNING = r"""
(() => {
  const stopBtn = document.querySelector("button.send-button.running, ms-run-button button.running") || Array.from(document.querySelectorAll("button")).find((b) => {
    const al = (b.getAttribute("aria-label") || "").toLowerCase();
    const tt = (b.getAttribute("mattooltip") || b.getAttribute("title") || "").toLowerCase();
    const txt = (b.innerText || "").trim().toLowerCase();
    if (/bug|feedback|report/.test(al + " " + tt)) return false;
    return al.includes("stop") || al.includes("cancel") || txt === "stop" || txt === "עצור" || txt === "stop_circle";
  });
  if (!stopBtn) return { ok: false, error: "כפתור עצירה לא נמצא" };
  stopBtn.click();
  return { ok: true };
})()
"""


_JS_CLICK_RETRY = r"""
(() => {
  const btns = Array.from(document.querySelectorAll("button, [role='button']")).filter((b) => {
    const r = b.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    if (b.closest("ms-expandable-turn, ms-console-step-plan, pre, code")) return false;
    const t = ((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")).trim().toLowerCase();
    return /^(retry|try again|נסה שוב)$/.test(t);
  });
  const target = btns.length ? btns[btns.length - 1] : null;
  if (!target) return { ok: false, error: "כפתור Retry לא נמצא בדף" };
  target.click();
  return { ok: true };
})()
"""


def _js_expand_thoughts(turn_index: int | None = None, expand_details: bool = True, expand_only: bool = False) -> str:
    idx_js = "null" if turn_index is None else str(int(turn_index))
    det_js = "true" if expand_details else "false"
    only_js = "true" if expand_only else "false"
    return f"""
(() => {{
  const wantIdx = {idx_js};
  const expandDetails = {det_js};
  const expandOnly = {only_js};
  const turns = Array.from(document.querySelectorAll(".turn-container .turn, ms-chat-turn, [data-turn-role], [data-message-author-role]"))
    .filter((n, _, arr) => !arr.some((o) => o !== n && o.contains(n)));
  if (!turns.length) return {{ ok: false, error: "לא נמצאו הודעות בדף" }};

  let target = null;
  if (wantIdx !== null && turns[wantIdx]) {{
    target = turns[wantIdx];
  }} else {{
    for (let i = turns.length - 1; i >= 0; i--) {{
      const n = turns[i];
      if (!n.classList.contains("input")) {{
        target = n;
        break;
      }}
    }}
  }}
  if (!target) return {{ ok: false, error: "הודעת המודל לא נמצאה" }};

  const rawToggles = Array.from(
    target.querySelectorAll("ms-expandable-turn button.header-trigger, button.model-thought-toggle, .mat-expansion-panel-header, details > summary, button, [role='button'], ms-expandable-turn .header")
  ).filter((tb) => {{
    if (tb.closest("ms-console-step-plan")) return false;
    if (tb.matches(".header") && tb.querySelector("button, [role='button']")) return false;
    return true;
  }});
  const toggles = rawToggles.filter((tb, idx) => {{
    if (rawToggles.indexOf(tb) !== idx) return false;
    return !rawToggles.some((o) => o !== tb && tb.contains(o));
  }});

  let clicked = 0;
  let alreadyOpen = 0;
  for (const tb of toggles) {{
    const icons = Array.from(tb.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
      .map((ic) => (ic.innerText || "").trim().toLowerCase())
      .join(" ");
    const txt = (tb.innerText || tb.getAttribute("aria-label") || "").trim();
    if (
      icons.includes("summarize_auto") ||
      /action history|thoughts?|thinking|ran for|worked for|thought for|היסטוריית פעולות|מחשבה|מַחֲשָׁבָה|רץ למשך|חשב/i.test(txt)
    ) {{
      const expTurn = tb.closest("ms-expandable-turn");
      const expBody = expTurn ? expTurn.querySelector(".body, .content, [class*='body']") : null;
      const isExp =
        tb.getAttribute("aria-expanded") === "true" ||
        icons.includes("expand_less") ||
        icons.includes("keyboard_arrow_down") ||
        Boolean(tb.closest("details[open], .mat-expanded")) ||
        Boolean(expBody && expBody.getBoundingClientRect().height > 18);
      if (isExp) {{
        alreadyOpen += 1;
        if (expandOnly) continue;
      }}
      tb.click();
      clicked += 1;
    }}
  }}

  let detailsClicked = 0;
  if (expandDetails) {{
    const hoverTargets = [
      target,
      ...Array.from(target.querySelectorAll("ms-expandable-turn, ms-expandable-turn .container, ms-expandable-turn .header, ms-expandable-turn .body, [class*='thought']")),
    ];
    for (const ht of hoverTargets) {{
      try {{
        ht.dispatchEvent(new MouseEvent("mouseenter", {{ bubbles: true }}));
        ht.dispatchEvent(new MouseEvent("mouseover", {{ bubbles: true }}));
        ht.dispatchEvent(new MouseEvent("mousemove", {{ bubbles: true }}));
      }} catch (e) {{}}
    }}
    const detBtns = Array.from(target.querySelectorAll("button, [role='button'], a")).filter((b) => {{
      const label = ((b.innerText || "") + " " + (b.getAttribute("aria-label") || "") + " " + (b.getAttribute("mattooltip") || "")).trim();
      return /show details|הצג פרטים/i.test(label) && !/hide details|הסתר פרטים/i.test(label);
    }});
    for (const db of detBtns) {{
      try {{
        db.click();
        detailsClicked += 1;
      }} catch (e) {{}}
    }}
    if (detailsClicked === 0) {{
      const innerBtns = Array.from(
        target.querySelectorAll("ms-expandable-turn .body button, ms-expandable-turn .content button, [class*='thought'] button, .mat-expansion-panel .mat-expansion-panel-header")
      ).filter((b) => !b.closest("ms-console-step-plan"));
      for (const ib of innerBtns) {{
        const ariaExp = ib.getAttribute("aria-expanded");
        const ibIcons = Array.from(ib.querySelectorAll("mat-icon, .material-icons, .material-symbols-outlined"))
          .map((ic) => (ic.innerText || "").trim().toLowerCase()).join(" ");
        if (ariaExp === "false" || ibIcons.includes("keyboard_arrow_down") || ibIcons.includes("chevron_right") || ibIcons.includes("expand_more")) {{
          try {{
            ib.click();
            detailsClicked += 1;
          }} catch (e) {{}}
        }}
      }}
    }}
  }}

  return {{ ok: (clicked > 0 || detailsClicked > 0 || alreadyOpen > 0), clicked, detailsClicked, alreadyOpen }};
}})()
"""


_JS_TOGGLE_MIC = r"""
(() => {
  __FIND_PROMPT_HELPER__
  const el = _GC_FIND_PROMPT_EL();
  if (!el) return { ok: false, error: "תיבת הכתיבה בדף לא נמצאה" };

  let composerRoot = el.closest(".input-container, .bottom-container") || el.parentElement || document.body;
  if (composerRoot === el.parentElement) {
    let cur = el.parentElement;
    for (let i = 0; i < 6 && cur && cur !== document.body; i++) {
      const r = cur.getBoundingClientRect();
      if (r.height > 40 && r.height < 360 && cur.querySelectorAll("button").length >= 1) {
        composerRoot = cur;
      }
      if (r.height >= 360) break;
      cur = cur.parentElement;
    }
  }

  const micBtn = composerRoot.querySelector("ms-stt-button button") || Array.from(composerRoot.querySelectorAll("button")).find((b) => {
    const meta = ((b.getAttribute("aria-label") || "") + " " + (b.getAttribute("mattooltip") || "") + " " + (b.getAttribute("title") || "") + " " + (b.innerText || "")).toLowerCase();
    return /mic|voice|dictat|record|הקלט|מיקרופון|speech/.test(meta);
  });
  if (!micBtn) return { ok: false, error: "כפתור מיקרופון לא נמצא בתיבת ההודעה בדף" };
  micBtn.click();
  return { ok: true };
})()
""".replace("__FIND_PROMPT_HELPER__", _JS_FIND_PROMPT_HELPER)


_JS_OPEN_MODE_MENU = r"""
(() => {
  __FIND_PROMPT_HELPER__
  const el = _GC_FIND_PROMPT_EL();
  if (!el) return { ok: false, error: "תיבת הכתיבה בדף לא נמצאה" };

  let composerRoot = el.closest(".input-container, .bottom-container") || el.parentElement || document.body;
  if (composerRoot === el.parentElement) {
    let cur = el.parentElement;
    for (let i = 0; i < 6 && cur && cur !== document.body; i++) {
      const r = cur.getBoundingClientRect();
      if (r.height > 40 && r.height < 360 && cur.querySelectorAll("button").length >= 1) {
        composerRoot = cur;
      }
      if (r.height >= 360) break;
      cur = cur.parentElement;
    }
  }

  const modeBtn = document.querySelector("ms-mode-selector button.mode-selector-button, ms-mode-selector button") || composerRoot.querySelector("ms-mode-selector button") || Array.from(composerRoot.querySelectorAll("button")).find((b) => {
    if (b.closest("ms-add-media-menu, ms-stt-button")) return false;
    const al = ((b.getAttribute("aria-label") || "") + " " + (b.getAttribute("mattooltip") || "") + " " + (b.getAttribute("title") || "")).toLowerCase();
    const txt = (b.innerText || "").trim();
    if (!txt && !al) return false;
    if (/bug|feedback|mic|voice|record|add|attach|upload|send|stop|arrow_upward|שלח|עצור|הקלט/.test(al + " " + txt.toLowerCase())) return false;
    const hasArrow = txt.includes("expand_more") || txt.includes("keyboard_arrow_down") || txt.includes("▾") || Boolean(b.querySelector("mat-icon, svg")) || (b.getAttribute("aria-haspopup") || "").length > 0;
    const looksLikeMode = /default|ברירת|מחדל|flash|pro|thinking|fast|mode/i.test(txt + " " + al);
    return looksLikeMode || (hasArrow && txt.length >= 2 && txt.length <= 36);
  });
  if (!modeBtn) return { ok: false, error: "תפריט מצבים לא נמצא בדף" };
  modeBtn.click();
  return { ok: true, expanded: modeBtn.getAttribute("aria-expanded") };
})()
""".replace("__FIND_PROMPT_HELPER__", _JS_FIND_PROMPT_HELPER)


def _js_answer_question(option_indices: list[int], other_text: str, submit: bool, skip: bool) -> str:
    idx_json = json.dumps(option_indices)
    other_json = json.dumps(other_text)
    sub_js = "true" if submit else "false"
    skip_js = "true" if skip else "false"
    return f"""
(() => {{
  const wantIndices = {idx_json};
  const otherText = {other_json};
  const doSubmit = {sub_js};
  const doSkip = {skip_js};

  const dialogRoots = Array.from(
    document.querySelectorAll("mat-dialog-container, [role='dialog'], .cdk-overlay-pane, [class*='ask-question'], [class*='question-card'], [class*='clarif']")
  );
  let targetDlg = null;
  for (const dlg of dialogRoots) {{
    const fullTxt = (dlg.innerText || "").trim();
    if (!fullTxt || /submit bug|send feedback|tell us what went wrong|privacy policy|שלח באג|משוב/i.test(fullTxt)) continue;
    const optionEls = Array.from(dlg.querySelectorAll("[role='radio'], [role='checkbox'], input[type='radio'], input[type='checkbox'], label, [class*='option']"));
    if (optionEls.length >= 2) {{
      targetDlg = dlg;
      break;
    }}
  }}
  if (!targetDlg) return {{ ok: false, error: "חלון השאלה בדף כבר נסגר או אינו זמין" }};

  if (doSkip) {{
    const skipBtn = Array.from(targetDlg.querySelectorAll("button")).find((b) => /skip|dismiss|cancel|דלג|בטל/i.test((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")));
    if (skipBtn) skipBtn.click();
    return {{ ok: true }};
  }}

  const optionEls = Array.from(targetDlg.querySelectorAll("[role='radio'], [role='checkbox'], input[type='radio'], input[type='checkbox'], label, [class*='option']"))
    .filter((el) => el.getBoundingClientRect().height >= 16 && (el.innerText || "").trim().length > 0);
  const topOptions = optionEls.filter((el) => !optionEls.some((o) => o !== el && o.contains(el)));

  for (const idx of wantIndices) {{
    if (topOptions[idx]) topOptions[idx].click();
  }}

  if (otherText) {{
    const inp = targetDlg.querySelector("input[type='text'], textarea");
    if (inp) {{
      inp.focus();
      inp.value = otherText;
      inp.dispatchEvent(new Event("input", {{ bubbles: true }}));
      inp.dispatchEvent(new Event("change", {{ bubbles: true }}));
    }}
  }}

  if (doSubmit) {{
    setTimeout(() => {{
      const subBtn = Array.from(targetDlg.querySelectorAll("button")).find((b) => /submit|send|confirm|next|continue|שלח|אשר|המשך/i.test((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")));
      if (subBtn && !subBtn.disabled) subBtn.click();
    }}, 90);
  }}
  return {{ ok: true }};
}})()
"""


def _extract_studio_app_id(url: str) -> str:
    m = re.search(r"/apps/([^/?#]+)", str(url or ""))
    return m.group(1).strip() if m else ""


class StudioChatBridge:
    """Manages an isolated background WebView synced with Gemini Control chat UI."""

    def __init__(
        self,
        cfg: ServerConfig,
        log_fn: Callable[[str], None],
        *,
        account_id: str = "default",
        account_name: str = "חשבון ראשי",
        profile_dir: str = "",
        studio_url: str = "",
        on_history_synced: Callable[[str, list[dict[str, Any]], str], None] | None = None,
    ):
        self.cfg = cfg
        self._on_history_synced = on_history_synced
        self._log = log_fn
        self.account_id: str = str(account_id or "default").strip() or "default"
        self.account_name: str = str(account_name or "חשבון ראשי").strip()
        self.profile_dir: str = str(profile_dir or getattr(cfg, "webview_profile_dir", "")).strip()
        self._lock = threading.RLock()
        self._action_lock = threading.RLock()
        self._window: Any = None
        self._allow_destroy: bool = False
        self._stop_ev = threading.Event()
        self._sync_thread: threading.Thread | None = None

        self.studio_url: str = str(studio_url or getattr(cfg, "studio_url", "") or "").strip()
        self.current_page_url: str = self.studio_url
        self.status: str = "idle"  # idle | starting | needs_login | ready | running | error
        self.bg_visible: bool = False
        self.active_title: str = "שיחה חדשה"
        self._sticky_title: str = ""
        self.first_user_text: str = ""
        self.running: bool = False
        self.running_label: str = ""
        self.mic_active: bool = False
        self.current_mode: str = "ברירת מחדל"
        self.modes: list[dict[str, Any]] = []
        self.composer_draft: str = ""
        self.pending_question: dict[str, Any] | None = None
        self.messages: list[dict[str, Any]] = []
        self.history: list[dict[str, Any]] = []
        self.last_error: str = ""
        self.chat_error: str = ""
        self.last_sync_at: float | None = None
        self._pending_optimistic_user: list[dict[str, Any]] = []
        self._initial_history_synced: bool = False

        # Non-blocking background Hebrew translation cache for Thoughts/Steps
        self._tr_lock = threading.RLock()
        self._tr_cache: dict[str, str] = {}
        self._tr_inflight: set[str] = set()
        self._tr_queue: queue.Queue[str] = queue.Queue()
        self._tr_thread: threading.Thread | None = None

    def attach_window(self, win: Any) -> None:
        with self._lock:
            self._window = win
            if self.status == "idle":
                self.status = "starting"
        self._ensure_sync_loop()
        self._ensure_translate_worker()

    def _ensure_sync_loop(self) -> None:
        with self._lock:
            if self._sync_thread is not None and self._sync_thread.is_alive():
                return
            self._stop_ev.clear()
            th = threading.Thread(target=self._sync_loop, daemon=True, name="studio-chat-sync")
            self._sync_thread = th
        th.start()

    def _ensure_translate_worker(self) -> None:
        with self._tr_lock:
            if self._tr_thread is not None and self._tr_thread.is_alive():
                return
            th = threading.Thread(target=self._translate_loop, daemon=True, name="studio-chat-tr")
            self._tr_thread = th
        th.start()

    def _cache_key(self, text: str) -> str:
        return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()

    def _enqueue_translation(self, text: str) -> None:
        s = (text or "").strip()
        if not s or _instant_hebrew_header(s) is not None or not _needs_hebrew_translation(s):
            return
        k = self._cache_key(s)
        with self._tr_lock:
            if k in self._tr_cache or k in self._tr_inflight:
                return
            self._tr_inflight.add(k)
        self._ensure_translate_worker()
        self._tr_queue.put(s)

    def _get_cached_hebrew(self, text: str) -> str:
        s = (text or "").strip()
        if not s:
            return ""
        inst = _instant_hebrew_header(s)
        if inst is not None:
            return inst
        if not _needs_hebrew_translation(s):
            return s
        k = self._cache_key(s)
        with self._tr_lock:
            cached = self._tr_cache.get(k)
        if cached is not None:
            return cached
        self._enqueue_translation(s)
        return s

    def _translate_loop(self) -> None:
        while not self._stop_ev.is_set():
            try:
                text = self._tr_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            k = self._cache_key(text)
            try:
                tr_map, failed = _translate_batch_en_to_he([text])
                he = tr_map.get(text.strip())
                if he and text.strip() not in failed:
                    with self._tr_lock:
                        self._tr_cache[k] = he
            except Exception:
                pass
            finally:
                with self._tr_lock:
                    self._tr_inflight.discard(k)

    def stop(self) -> None:
        self._stop_ev.set()
        with self._lock:
            win = self._window
            self._window = None
        if win is not None:
            if sys.platform == "win32":
                try:
                    native = getattr(win, "native", None)
                    if native is not None and not getattr(native, "IsDisposed", False):
                        from System import Action  # type: ignore

                        if getattr(native, "InvokeRequired", False):
                            native.BeginInvoke(Action(lambda: native.Close() if not getattr(native, "IsDisposed", False) else None))
                        else:
                            native.Close()
                        return
                except Exception:
                    pass
            try:
                win.destroy()
            except Exception:
                pass

    def _enrich_messages_hebrew(self, raw_msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in raw_msgs:
            m_copy = dict(m)
            err_raw = str(m.get("error") or "").strip()
            if err_raw:
                m_copy["error_he"] = _instant_hebrew_error(err_raw)
            raw_steps = m.get("steps") or []
            if raw_steps:
                enriched_steps = []
                for st in raw_steps:
                    st_copy = dict(st)
                    t_raw = str(st.get("title") or "").strip()
                    b_raw = str(st.get("body") or "").strip()
                    st_copy["title_he"] = self._get_cached_hebrew(t_raw) if t_raw else ""
                    st_copy["body_he"] = self._get_cached_hebrew(b_raw) if b_raw else ""
                    enriched_steps.append(st_copy)
                m_copy["steps"] = enriched_steps
                thought_steps = [s for s in enriched_steps if s.get("kind") == "thought" and not str(s.get("title") or "").startswith("<truncated")]
                if thought_steps:
                    with_body = [s for s in thought_steps if s.get("body")]
                    m_copy["latest_thought"] = with_body[-1] if with_body else thought_steps[-1]
                else:
                    m_copy["latest_thought"] = enriched_steps[-1]
            elif isinstance(m.get("latest_thought"), dict):
                lt = dict(m["latest_thought"])
                t_raw = str(lt.get("title") or "").strip()
                b_raw = str(lt.get("body") or "").strip()
                lt["title_he"] = self._get_cached_hebrew(t_raw) if t_raw else ""
                lt["body_he"] = self._get_cached_hebrew(b_raw) if b_raw else ""
                m_copy["latest_thought"] = lt
            raw_plan = m.get("step_plan") or []
            if raw_plan:
                m_copy["step_plan"] = [
                    {
                        **dict(sp),
                        "title_he": self._get_cached_hebrew(str(sp.get("title") or "").strip()) if sp.get("title") else "",
                    }
                    for sp in raw_plan
                ]
            out.append(m_copy)
        return out

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            msgs = self._enrich_messages_hebrew(list(self.messages))
            for opt in self._pending_optimistic_user:
                if not any(m.get("role") == "user" and m.get("text") == opt.get("text") for m in msgs[-4:]):
                    msgs.append(opt)
            return {
                "success": True,
                "account_id": self.account_id,
                "account_name": self.account_name,
                "status": self.status,
                "studio_url": self.studio_url,
                "current_page_url": self.current_page_url,
                "bg_visible": self.bg_visible,
                "active_title": self.active_title,
                "running": self.running,
                "running_label": self.running_label,
                "running_label_he": self._get_cached_hebrew(self.running_label) if self.running_label else "",
                "mic_active": self.mic_active,
                "current_mode": self.current_mode,
                "current_mode_he": _translate_mode_he(self.current_mode),
                "modes": [
                    {**m, "title_he": m.get("title_he") or _translate_mode_he(m.get("title", ""), m.get("desc", ""))}
                    for m in self.modes
                ],
                "composer_draft": self.composer_draft,
                "pending_question": self.pending_question,
                "messages": msgs,
                "history": list(self.history),
                "last_error": self.last_error,
                "chat_error": self.chat_error,
                "chat_error_he": _instant_hebrew_error(self.chat_error) if self.chat_error else "",
                "last_sync_at": self.last_sync_at,
            }

    def get_summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "account_id": self.account_id,
                "account_name": self.account_name,
                "status": self.status,
                "bg_visible": self.bg_visible,
                "active_title": self.active_title,
                "running": self.running,
                "running_label": self.running_label,
                "running_label_he": self._get_cached_hebrew(self.running_label) if self.running_label else "",
                "mic_active": self.mic_active,
                "current_mode": self.current_mode,
                "current_mode_he": _translate_mode_he(self.current_mode),
                "messages_count": len(self.messages),
                "history_count": len(self.history),
            }

    def _eval(self, script: str) -> Any:
        with self._lock:
            win = self._window
        if win is None:
            return None
        try:
            return win.evaluate_js(script)
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
            return None

    def poll_once(self) -> dict[str, Any]:
        with self._lock:
            win_ref = self._window
            is_vis = self.bg_visible
        if win_ref is not None and is_vis:
            try:
                real_u = str(win_ref.get_current_url() or "").strip()
                if real_u and real_u != "about:blank":
                    with self._lock:
                        self.current_page_url = real_u
            except Exception:
                pass
        res = self._eval(_JS_INSPECT_STATE)
        if not isinstance(res, dict):
            return self.get_state()

        now = time.time()
        st = str(res.get("state") or "loading")
        scraped_msgs = res.get("messages") or []
        with self._lock:
            self.last_sync_at = now
            self.mic_active = bool(res.get("micActive"))
            if res.get("currentMode"):
                self.current_mode = str(res["currentMode"])
            self.composer_draft = str(res.get("composerDraft") or "")
            self.pending_question = res.get("pendingQuestion") if isinstance(res.get("pendingQuestion"), dict) else None

            if st == "needs_login":
                self.status = "needs_login"
                self.running = False
                self.running_label = ""
                self.chat_error = ""
                self.last_error = "נדרשת התחברות לחשבון גוגל בחלון הרקע"
            elif st == "loading":
                if self.status == "idle":
                    self.status = "starting"
            else:
                self.status = "running" if res.get("running") else "ready"
                self.running = bool(res.get("running"))
                self.running_label = str(res.get("runningLabel") or "")
                self.chat_error = str(res.get("chatError") or "").strip()
                self.last_error = ""
                if res.get("url"):
                    self.current_page_url = str(res["url"])
                raw_title = str(res.get("title") or "").strip()
                generic_titles = {"remix gemini control", "gemini control", "google ai studio", "gemini", ""}
                if raw_title and raw_title.lower() not in generic_titles:
                    self._sticky_title = raw_title
                    self.active_title = raw_title
                elif self._sticky_title:
                    self.active_title = self._sticky_title
                elif raw_title:
                    self.active_title = raw_title
                if isinstance(scraped_msgs, list):
                    self.messages = scraped_msgs
                    first_u = next((str(m.get("text") or "").strip() for m in scraped_msgs if m.get("role") == "user" and str(m.get("text") or "").strip()), "")
                    self.first_user_text = first_u[:180]
                    self._pending_optimistic_user = [
                        opt for opt in self._pending_optimistic_user
                        if not any(m.get("role") == "user" and m.get("text") == opt.get("text") for m in scraped_msgs[-4:])
                    ]
                    # Queue any new step bodies & plans for background Hebrew translation
                    for m in scraped_msgs[-10:]:
                        for step in (m.get("steps") or []):
                            self._enqueue_translation(str(step.get("title") or ""))
                            self._enqueue_translation(str(step.get("body") or ""))
                        for sp in (m.get("step_plan") or []):
                            self._enqueue_translation(str(sp.get("title") or ""))
        return self.get_state()

    def _sync_loop(self) -> None:
        while not self._stop_ev.is_set():
            try:
                self.poll_once()
                if not self._initial_history_synced and self.status in ("ready", "running"):
                    res_h = self.sync_history()
                    if res_h.get("history"):
                        self._initial_history_synced = True
            except Exception:
                pass
            delay = 0.65 if self.running else (1.5 if self.status in ("starting", "needs_login") else 1.2)
            self._stop_ev.wait(timeout=delay)

    def browser_nav(self, nav_action: str, url: str = "") -> dict[str, Any]:
        act = str(nav_action or "").strip().lower()
        with self._lock:
            win = self._window
        if win is None:
            return {"success": False, "error": "דפדפן החשבון עדיין לא אותחל"}
        try:
            if act == "navigate":
                clean = str(url or "").strip()
                if not clean:
                    return {"success": False, "error": "כתובת חסרה"}
                if "://" not in clean and not clean.startswith("about:"):
                    clean = "https://" + clean
                with self._lock:
                    self.current_page_url = clean
                win.load_url(clean)
                return {"success": True, "url": clean}
            if act == "back":
                win.evaluate_js("window.history.back()")
                return {"success": True}
            if act == "forward":
                win.evaluate_js("window.history.forward()")
                return {"success": True}
            if act == "reload":
                win.evaluate_js("window.location.reload()")
                return {"success": True}
            if act == "stop":
                win.evaluate_js("window.stop()")
                return {"success": True}
            return {"success": False, "error": f"Unknown nav action: {act}"}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def navigate(self, url: str) -> dict[str, Any]:
        clean = str(url or "").strip()
        if not clean:
            return {"success": False, "error": "כתובת חסרה"}
        with self._lock:
            win = self._window
            self.current_page_url = clean
        if win is None:
            return {"success": False, "error": "דפדפן החשבון עדיין לא אותחל"}
        try:
            win.load_url(clean)
        except Exception as exc:
            return {"success": False, "error": str(exc)}
        return {"success": True, "account_id": self.account_id, "url": clean}

    def eval_js(self, script: str) -> dict[str, Any]:
        js = str(script or "").strip()
        if not js:
            return {"success": False, "error": "חסר קוד JavaScript להרצה"}
        with self._lock:
            win = self._window
        if win is None:
            return {"success": False, "error": "דפדפן החשבון עדיין לא אותחל"}
        try:
            res = win.evaluate_js(js)
            return {"success": True, "account_id": self.account_id, "result": res}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def set_studio_url(self, url: str) -> dict[str, Any]:
        clean = str(url or "").strip()
        if not clean:
            return {"success": False, "error": "כתובת חסרה"}
        with self._lock:
            self.studio_url = clean
            self.current_page_url = clean
            self.status = "starting"
            self.messages = []
            self.history = []
            self._sticky_title = ""
            self.first_user_text = ""
            self._initial_history_synced = False
            win = self._window
        if win is not None:
            try:
                win.load_url(clean)
            except Exception as exc:
                return {"success": False, "error": str(exc)}
        return {"success": True, **self.get_state()}

    def toggle_window(self, visible: bool | None = None) -> dict[str, Any]:
        with self._lock:
            win = self._window
            target = (not self.bg_visible) if visible is None else bool(visible)
        if win is None:
            return {"success": False, "error": "חלון הרקע עדיין לא אותחל"}
        try:
            if target:
                if sys.platform == "win32":
                    def _fg() -> None:
                        for _ in range(15):
                            if getattr(win, "native", None) is not None:
                                break
                            time.sleep(0.1)
                        try:
                            import ctypes
                            from System import Action  # type: ignore
                            from System.Windows.Forms import FormWindowState  # type: ignore

                            native = getattr(win, "native", None)
                            if native is None or getattr(native, "IsDisposed", False):
                                return

                            def _do_show() -> None:
                                try:
                                    if getattr(native, "IsDisposed", False):
                                        return
                                    native.TopMost = True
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
                                native.BeginInvoke(Action(_do_show))
                            else:
                                _do_show()
                            time.sleep(0.55)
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
                    threading.Thread(target=_fg, daemon=True, name="win-fg").start()
                else:
                    try:
                        win.show()
                    except Exception:
                        pass
                    try:
                        win.restore()
                    except Exception:
                        pass
            else:
                if sys.platform == "win32":
                    try:
                        from System import Action  # type: ignore
                        native = getattr(win, "native", None)
                        if native is not None and not getattr(native, "IsDisposed", False):
                            if getattr(native, "InvokeRequired", False):
                                native.BeginInvoke(Action(lambda: native.Hide() if not getattr(native, "IsDisposed", False) else None))
                            else:
                                native.Hide()
                        else:
                            win.hide()
                    except Exception:
                        win.hide()
                else:
                    win.hide()
            with self._lock:
                self.bg_visible = target
            return {"success": True, "bg_visible": target}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def sync_history(self) -> dict[str, Any]:
        with self._action_lock:
            with self._lock:
                win = self._window
            if win is None:
                return {"success": False, "error": "דפדפן הרקע עדיין לא מוכן"}
            opened = self._eval(_JS_FIND_PLUS_AND_OPEN)
            if not isinstance(opened, dict) or not opened.get("ok"):
                return {"success": False, "error": (opened or {}).get("error", "לא ניתן לפתוח את רשימת השיחות")}
            menu = None
            for _ in range(14):
                time.sleep(0.09)
                cand = self._eval(_JS_READ_MENU_ITEMS)
                if isinstance(cand, dict) and cand.get("items"):
                    menu = cand
                    if any(not it.get("isNew") for it in (cand.get("items") or [])):
                        break
            self._eval(_JS_CLOSE_MENU)
            items = (menu or {}).get("items") or []
            cleaned = [it for it in items if not it.get("isNew")]
            active_t = str((menu or {}).get("activeTitle") or "").strip()
            with self._lock:
                if cleaned:
                    self.history = cleaned
                if active_t:
                    self.active_title = active_t
            if cleaned and self._on_history_synced is not None:
                try:
                    self._on_history_synced(self.account_id, cleaned, active_t)
                except Exception:
                    pass
            return {"success": True, "history": cleaned, "active_title": active_t}

    def new_chat(self) -> dict[str, Any]:
        with self._action_lock:
            opened = self._eval(_JS_FIND_PLUS_AND_OPEN)
            if not isinstance(opened, dict) or not opened.get("ok"):
                return {"success": False, "error": (opened or {}).get("error", "כפתור שיחה חדשה לא נמצא")}
            time.sleep(0.25)
            clicked = self._eval(_js_click_menu_item(pick_new=True))
            if not isinstance(clicked, dict) or not clicked.get("ok"):
                self._eval(_JS_CLOSE_MENU)
                return {"success": False, "error": (clicked or {}).get("error", "פתיחת שיחה חדשה נכשלה")}
            with self._lock:
                self.messages = []
                self._pending_optimistic_user = []
                self.active_title = "שיחה חדשה"
                self._sticky_title = "שיחה חדשה"
                self.first_user_text = ""
                self.running = False
                self.running_label = ""
                self.pending_question = None
            time.sleep(0.5)
            self.poll_once()
            return {"success": True, **self.get_state()}

    def select_chat(self, title: str) -> dict[str, Any]:
        clean_title = str(title or "").strip()
        if not clean_title:
            return {"success": False, "error": "חסרה כותרת שיחה"}
        with self._action_lock:
            opened = self._eval(_JS_FIND_PLUS_AND_OPEN)
            if not isinstance(opened, dict) or not opened.get("ok"):
                return {"success": False, "error": (opened or {}).get("error", "תפריט שיחות לא נפתח")}
            clicked = None
            for _ in range(14):
                time.sleep(0.09)
                menu = self._eval(_JS_READ_MENU_ITEMS)
                if isinstance(menu, dict) and any(not it.get("isNew") for it in (menu.get("items") or [])):
                    clicked = self._eval(_js_click_menu_item(target_title=clean_title, pick_new=False))
                    break
            if not isinstance(clicked, dict) or not clicked.get("ok"):
                time.sleep(0.22)
                clicked = self._eval(_js_click_menu_item(target_title=clean_title, pick_new=False))
            if not isinstance(clicked, dict) or not clicked.get("ok"):
                self._eval(_JS_CLOSE_MENU)
                return {"success": False, "error": (clicked or {}).get("error", "השיחה לא נמצאה")}
            with self._lock:
                self.active_title = clean_title
                self._sticky_title = clean_title
                self.messages = []
                self._pending_optimistic_user = []
                self.pending_question = None
                self.first_user_text = ""
            time.sleep(0.65)
            self.poll_once()
            return {"success": True, **self.get_state()}

    def expand_thoughts(
        self,
        turn_index: int | None = None,
        expand_details: bool = True,
        expand_only: bool = False,
    ) -> dict[str, Any]:
        res = self._eval(_js_expand_thoughts(turn_index, expand_details=expand_details, expand_only=expand_only))
        if expand_details and not (res or {}).get("detailsClicked"):
            time.sleep(0.28)
            res2 = self._eval(_js_expand_thoughts(turn_index, expand_details=True, expand_only=True))
            if isinstance(res2, dict) and res2.get("ok"):
                res = res2
        time.sleep(0.32)
        self.poll_once()
        # Brief bounded wait so newly opened thoughts translate cleanly right away
        deadline = time.time() + 1.8
        while time.time() < deadline:
            with self._tr_lock:
                if not self._tr_inflight:
                    break
            time.sleep(0.15)
        return {"success": True, "toggled": bool((res or {}).get("ok")), **self.get_state()}

    def toggle_mic(self) -> dict[str, Any]:
        res = self._eval(_JS_TOGGLE_MIC)
        if not isinstance(res, dict) or not res.get("ok"):
            return {"success": False, "error": (res or {}).get("error", "כפתור המיקרופון לא נמצא בדף")}
        time.sleep(0.22)
        return {"success": True, **self.poll_once()}

    def get_modes(self) -> dict[str, Any]:
        self._eval(_JS_CLOSE_MENU)
        time.sleep(0.08)
        opened = self._eval(_JS_OPEN_MODE_MENU)
        if not isinstance(opened, dict) or not opened.get("ok"):
            return {"success": False, "error": (opened or {}).get("error", "תפריט מצבים לא נמצא"), "modes": list(self.modes)}
        time.sleep(0.35)
        menu = self._eval(_JS_READ_MENU_ITEMS)
        debug_ov = None
        if not (menu or {}).get("items"):
            debug_ov = self._eval(r"""(() => Array.from(document.querySelectorAll('.cdk-overlay-pane, [role="menu"], [role="listbox"], ms-mode-selector *')).slice(0, 25).map(e => ({tag: e.tagName, cls: String(e.className||'').slice(0,60), role: e.getAttribute('role'), w: Math.round(e.getBoundingClientRect().width), h: Math.round(e.getBoundingClientRect().height), t: (e.innerText||'').trim().slice(0,100)})))()""")
        self._eval(_JS_CLOSE_MENU)
        items = (menu or {}).get("items") or []
        cleaned = [
            {
                "index": it.get("index", idx),
                "title": it.get("title", ""),
                "title_he": _translate_mode_he(it.get("title", ""), it.get("date", "")),
                "desc": it.get("date", ""),
            }
            for idx, it in enumerate(items)
            if it.get("title")
        ]
        with self._lock:
            self.modes = cleaned
        res_out: dict[str, Any] = {
            "success": True,
            "modes": cleaned,
            "current_mode": self.current_mode,
            "current_mode_he": _translate_mode_he(self.current_mode),
        }
        if debug_ov is not None:
            res_out["debug_ov"] = debug_ov
        return res_out

    def select_mode(self, title: str) -> dict[str, Any]:
        clean = str(title or "").strip()
        if not clean:
            return {"success": False, "error": "יש לבחור מצב"}
        self._eval(_JS_CLOSE_MENU)
        time.sleep(0.08)
        opened = self._eval(_JS_OPEN_MODE_MENU)
        if not isinstance(opened, dict) or not opened.get("ok"):
            return {"success": False, "error": (opened or {}).get("error", "תפריט מצבים לא נפתח")}
        time.sleep(0.32)
        clicked = self._eval(_js_click_menu_item(target_title=clean, pick_new=False))
        if not isinstance(clicked, dict) or not clicked.get("ok"):
            self._eval(_JS_CLOSE_MENU)
            return {"success": False, "error": (clicked or {}).get("error", "המצב המבוקש לא נמצא")}
        time.sleep(0.35)
        return {"success": True, **self.poll_once()}

    def answer_question(
        self,
        option_indices: list[int] | None = None,
        other_text: str = "",
        submit: bool = True,
        skip: bool = False,
    ) -> dict[str, Any]:
        res = self._eval(_js_answer_question(option_indices or [], other_text, submit, skip))
        if not isinstance(res, dict) or not res.get("ok"):
            return {"success": False, "error": (res or {}).get("error", "השאלה אינה זמינה בדף")}
        time.sleep(0.45)
        return {"success": True, **self.poll_once()}

    def send_message(self, text: str, files: list[str] | None = None) -> dict[str, Any]:
        clean = str(text or "").strip()
        file_list = [str(f).strip() for f in (files or []) if str(f).strip()]
        if not clean and not file_list:
            return {"success": False, "error": "יש להקליד הודעה או לצרף קובץ"}

        parts = []
        if clean:
            parts.append(clean)
        if file_list:
            refs = "\n".join(f"[קובץ מצורף מהמחשב: {p}]" for p in file_list)
            parts.append(refs)
        full_prompt = "\n\n".join(parts)

        with self._action_lock:
            with self._lock:
                if self.status == "needs_login":
                    return {"success": False, "needs_login": True, "error": "נדרשת התחברות לגוגל בחלון הרקע"}
                if self._window is None:
                    return {"success": False, "error": "דפדפן הרקע עדיין נטען"}

            filled = self._eval(_js_fill_prompt(full_prompt))
            if not isinstance(filled, dict) or not filled.get("ok"):
                return {"success": False, "error": (filled or {}).get("error", "הזנת ההודעה לתיבת הצ׳אט נכשלה")}

            clicked_info: dict[str, Any] | None = None
            for _ in range(14):
                time.sleep(0.08)
                res = self._eval(_JS_CLICK_SEND_BUTTON)
                if isinstance(res, dict) and res.get("ok") and res.get("clicked"):
                    clicked_info = res
                    break
                if isinstance(res, dict) and not res.get("waiting"):
                    return {"success": False, "error": res.get("error", "כפתור השליחה בדף לא אותר")}

            if clicked_info is None:
                self._eval(_JS_PRESS_ENTER_PROMPT)

            verified = False
            last_status: dict[str, Any] | None = None
            for _ in range(6):
                time.sleep(0.12)
                st_chk = self._eval(_JS_CHECK_SEND_STATUS)
                if isinstance(st_chk, dict):
                    last_status = st_chk
                    if st_chk.get("running") or st_chk.get("draftLen") == 0:
                        verified = True
                        break

        if not verified:
            if clicked_info is None:
                return {
                    "success": False,
                    "error": "ההודעה הוקלדה בתיבה אך כפתור השליחה נשאר לא פעיל",
                    "detail": last_status,
                }
            return {
                "success": False,
                "error": "נלחץ כפתור השליחה אך ההודעה נותרה בתיבת הטקסט ולא נשלחה",
                "detail": last_status,
            }

        opt_atts = []
        for p in file_list:
            fname = os.path.basename(p) or p
            ext = os.path.splitext(fname)[1].lower()
            opt_atts.append({
                "name": fname,
                "kind": "image" if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp") else "file",
                "path": p,
            })
        with self._lock:
            self._pending_optimistic_user.append({
                "id": f"opt_{int(time.time() * 1000)}",
                "role": "user",
                "text": clean,
                "attachments": opt_atts,
            })
            self.running = True
            self.status = "running"
        self._log(f"נשלחה הודעה מהצ׳אט המקומי ({len(full_prompt)} תווים)")
        return {"success": True, **self.get_state()}

    def dispatch_trigger_prompt(
        self,
        prompt: str,
        *,
        chat_mode: str = "existing",
        chat_title: str = "",
        bound_first_prompt: str = "",
        on_bound_chat: Callable[[str, str], None] | None = None,
        wait_ready_sec: float = 90.0,
        target_app_url: str = "",
    ) -> dict[str, Any]:
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            return {"success": False, "error": "הודעת הטריגר ריקה"}

        mode = str(chat_mode or "existing").strip().lower()
        if mode not in ("existing", "new_then_continue", "always_new"):
            mode = "existing"

        want_url = str(target_app_url or "").strip()
        if want_url:
            want_app = _extract_studio_app_id(want_url)
            cur_app = _extract_studio_app_id(self.current_page_url or self.studio_url)
            if (want_app and cur_app != want_app) or (not want_app and self.current_page_url != want_url):
                self.set_studio_url(want_url)
                time.sleep(1.0)

        # 1. Wait for background chat window to be ready & idle
        deadline = time.time() + max(5.0, float(wait_ready_sec or 90.0))
        while time.time() < deadline and not self._stop_ev.is_set():
            with self._lock:
                win = self._window
                st = self.status
                is_run = self.running
            if st == "needs_login":
                return {"success": False, "needs_login": True, "error": f"נדרשת התחברות לגוגל בחשבון: {self.account_name}"}
            if win is not None and st in ("ready", "running") and not is_run:
                break
            time.sleep(0.8)

        with self._action_lock:
            with self._lock:
                if self._window is None:
                    return {"success": False, "error": "חלון הצ׳אט ברקע עדיין לא אותחל (פתח את האפליקציה במצב ממשק)"}
                if self.status == "needs_login":
                    return {"success": False, "needs_login": True, "error": "נדרשת התחברות לגוגל בחלון הצ׳אט"}

            target_title = str(chat_title or "").strip()
            bound_fp = str(bound_first_prompt or "").strip()

            if mode == "always_new":
                nc = self.new_chat()
                if not nc.get("success"):
                    return nc
                time.sleep(0.45)
                return self.send_message(clean_prompt)

            if mode == "new_then_continue" and not target_title and not bound_fp:
                # First run -> open a brand new chat, send, and capture its identity for future runs
                before_res = self.sync_history()
                before_titles = {str(it.get("title") or "").strip() for it in (before_res.get("history") or []) if str(it.get("title") or "").strip()}
                nc = self.new_chat()
                if not nc.get("success"):
                    return nc
                time.sleep(0.5)
                sent = self.send_message(clean_prompt)
                if not sent.get("success"):
                    return sent

                fp_marker = clean_prompt[:140]
                if on_bound_chat is not None:
                    try:
                        on_bound_chat("", fp_marker)
                    except Exception:
                        pass

                def _watch_new_title() -> None:
                    captured = ""
                    for wait_s in (3.0, 4.0, 6.0, 10.0):
                        if self._stop_ev.is_set():
                            return
                        time.sleep(wait_s)
                        try:
                            st_now = self.poll_once()
                            cur_t = str(st_now.get("active_title") or "").strip()
                            if cur_t and cur_t not in ("שיחה חדשה", "Remix Gemini Control", "Gemini Control", "Google AI Studio", "Gemini"):
                                captured = cur_t
                                break
                            h_res = self.sync_history()
                            items = h_res.get("history") or []
                            for it in items:
                                it_t = str(it.get("title") or "").strip()
                                if it_t and it_t not in before_titles:
                                    captured = it_t
                                    break
                            if captured:
                                break
                            if items:
                                top_t = str(items[0].get("title") or "").strip()
                                snippet = clean_prompt[:24].lower()
                                if top_t and snippet and snippet[:14] in top_t.lower():
                                    captured = top_t
                                    break
                        except Exception:
                            pass
                    if captured and on_bound_chat is not None:
                        try:
                            with self._lock:
                                self._sticky_title = captured
                                self.active_title = captured
                            on_bound_chat(captured, fp_marker)
                        except Exception:
                            pass

                threading.Thread(target=_watch_new_title, daemon=True, name="trigger-bind-chat").start()
                return sent

            # Case: existing OR new_then_continue (subsequent runs)
            want_title = "" if target_title == "__active__" else target_title
            with self._lock:
                cur_title = str(self.active_title or "").strip()
                cur_sticky = str(self._sticky_title or "").strip()
                cur_first = str(self.first_user_text or "").strip()

            already_in_chat = False
            if not want_title and not bound_fp:
                already_in_chat = True
            elif bound_fp and cur_first and cur_first.lower().startswith(bound_fp[:45].lower()):
                already_in_chat = True
            elif want_title and (cur_title.lower() == want_title.lower() or cur_sticky.lower() == want_title.lower()):
                already_in_chat = True

            if not already_in_chat:
                items: list[dict[str, Any]] = []
                for _try in range(3):
                    hist_res = self.sync_history()
                    items = hist_res.get("history") or []
                    if items:
                        break
                    time.sleep(0.55)
                chosen = ""
                if want_title:
                    wl = want_title.lower()
                    for it in items:
                        t = str(it.get("title") or "").strip()
                        if t == want_title or t.lower() == wl or wl in t.lower() or t.lower() in wl:
                            chosen = t
                            break
                if not chosen and bound_fp:
                    probe = bound_fp[:28].lower()
                    for it in items:
                        t = str(it.get("title") or "").strip()
                        if t and (probe[:16] in t.lower() or t.lower()[:16] in probe):
                            chosen = t
                            break
                pick_target = chosen or want_title
                if pick_target:
                    sel = self.select_chat(pick_target)
                    if sel.get("success"):
                        cur_title = pick_target
                        if mode == "new_then_continue" and chosen and chosen != want_title and on_bound_chat is not None:
                            try:
                                on_bound_chat(chosen, bound_fp)
                            except Exception:
                                pass
                        time.sleep(0.55)
                    elif mode == "existing":
                        return sel

            sent_res = self.send_message(clean_prompt)
            if isinstance(sent_res, dict):
                sent_res["selected_chat_title"] = str(cur_title or cur_sticky or want_title or "").strip()
                sent_res["chat_mode"] = mode
            return sent_res

    def stop_generation(self) -> dict[str, Any]:
        res = self._eval(_JS_STOP_RUNNING)
        with self._lock:
            self.running = False
            if self.status == "running":
                self.status = "ready"
        return {"success": bool((res or {}).get("ok")), **self.get_state()}

    def retry_last_error(self) -> dict[str, Any]:
        res = self._eval(_JS_CLICK_RETRY)
        if not isinstance(res, dict) or not res.get("ok"):
            return {"success": False, "error": (res or {}).get("error", "כפתור Retry לא נמצא בדף")}
        with self._lock:
            self.chat_error = ""
            self.running = True
            self.status = "running"
        time.sleep(0.45)
        return {"success": True, **self.poll_once()}

    def reload_and_sync(self) -> dict[str, Any]:
        with self._action_lock:
            with self._lock:
                win = self._window
                self.running = False
                self.running_label = ""
                self.chat_error = ""
                self.last_error = ""
                self._pending_optimistic_user = []
                self._sticky_title = ""
            if win is None:
                return {"success": False, "error": "דפדפן הרקע עדיין לא אותחל"}
            try:
                win.evaluate_js("window.location.reload()")
            except Exception as exc:
                return {"success": False, "error": str(exc)}
            time.sleep(1.1)
            st = self.poll_once()
            if st.get("status") in ("ready", "running"):
                try:
                    self.sync_history()
                except Exception:
                    pass
                st = self.poll_once()
            return {"success": True, **st}

    def inspect_dom(self) -> dict[str, Any]:
        js = r'''(() => {
          __FIND_PROMPT_HELPER__
          const promptEl = _GC_FIND_PROMPT_EL();
          if (!promptEl) return { ok: false, error: 'no prompt' };
          let panel = promptEl.closest('aside, section, main') || document.body;
          let cur = promptEl.parentElement;
          for (let i = 0; i < 9 && cur && cur !== document.body; i++) {
            const r = cur.getBoundingClientRect();
            if (r.height > 320 && r.width > 240 && r.width < window.innerWidth * 0.92) { panel = cur; break; }
            cur = cur.parentElement;
          }
          const nodes = [];
          const walk = (el, depth) => {
            if (!el || depth > 11 || nodes.length > 260) return;
            const r = el.getBoundingClientRect();
            const txt = (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 70);
            if (r.height > 8 && r.width > 20 && (depth <= 5 || el.tagName.includes('-') || (el.className && String(el.className).match(/turn|message|chat|prompt|model|user|bubble|response|thought|action|history|step|button/i)))) {
              nodes.push({
                d: depth,
                tag: el.tagName.toLowerCase(),
                cls: String(el.className || '').slice(0, 90),
                attrs: Array.from(el.attributes || []).filter(a => a.name.startsWith('data-') || a.name === 'role').map(a => a.name + '=' + a.value.slice(0, 30)),
                h: Math.round(r.height),
                w: Math.round(r.width),
                y: Math.round(r.top),
                c: el.children.length,
                t: txt
              });
            }
            for (const ch of el.children) walk(ch, depth + 1);
          };
          walk(panel, 0);
          const expandable = Array.from(document.querySelectorAll('ms-expandable-turn')).map((el, i) => ({
            i,
            h: Math.round(el.getBoundingClientRect().height),
            txt: (el.innerText || '').slice(0, 300),
            html: (el.innerHTML || '').slice(0, 900)
          }));
          const modeSel = document.querySelector('ms-mode-selector')?.outerHTML?.slice(0, 900) || '';
          const overlays = Array.from(document.querySelectorAll('.cdk-overlay-container > *, .cdk-overlay-pane, [role="menu"], [role="listbox"], .mat-mdc-menu-panel')).map(el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return {
              tag: el.tagName.toLowerCase(),
              cls: String(el.className || '').slice(0, 80),
              role: el.getAttribute('role') || '',
              w: Math.round(r.width),
              h: Math.round(r.height),
              disp: cs.display,
              vis: cs.visibility,
              op: cs.opacity,
              txt: (el.innerText || '').trim().slice(0, 160),
              html: (el.innerHTML || '').slice(0, 400)
            };
          });
          const firstTurn = document.querySelector(".turn-container .turn, ms-chat-turn");
          const turn0Html = firstTurn ? firstTurn.innerHTML.slice(0, 1400) : "";
          return { ok: true, panelTag: panel.tagName, nodes, expandable, modeSel, overlays, turn0Html };
        })()'''.replace("__FIND_PROMPT_HELPER__", _JS_FIND_PROMPT_HELPER)
        res = self._eval(js)
        return {"success": bool(isinstance(res, dict) and res.get("ok")), "dom": res}
