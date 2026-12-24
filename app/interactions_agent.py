# -*- coding: utf-8 -*-
"""Gemini Interactions API (google-genai) multi-turn agent loop connecting
Cua Driver (MIT) + Google ADK EnvironmentToolset + BackupHook + PolicyEngine.
"""

from __future__ import annotations

import json
import os
from typing import Any

from google import genai

from .cua_adapter import CuaDriverAdapter
from .env_tools import LocalEnvironmentToolset
from .policy import Decision, PolicyEngine


def build_tool_declarations() -> list[dict[str, Any]]:
    """Function declarations for Interactions API matching ADK EnvironmentToolset + Cua Driver."""
    return [
        # --- Google ADK EnvironmentToolset (4 official tools) ---
        {
            "type": "function",
            "name": "ReadFile",
            "description": "Read a text file with line numbers, or load a local image, video, audio, or PDF file into context.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file."},
                    "start_line": {"type": "integer", "description": "1-based start line (optional)."},
                    "end_line": {"type": "integer", "description": "1-based end line (optional)."},
                },
                "required": ["path"],
            },
        },
        {
            "type": "function",
            "name": "EditFile",
            "description": "Surgical text replacement in an existing file (automatic timestamped backup created before modification).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the existing file."},
                    "old_string": {"type": "string", "description": "Exact unique text to replace."},
                    "new_string": {"type": "string", "description": "Replacement text."},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
        {
            "type": "function",
            "name": "WriteFile",
            "description": "Create a new file or approved full rewrite (automatic timestamped backup created if file exists).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to write."},
                    "content": {"type": "string", "description": "Full file content."},
                },
                "required": ["path", "content"],
            },
        },
        {
            "type": "function",
            "name": "Execute",
            "description": "Run a shell command synchronously or asynchronously in background.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute."},
                    "timeout": {"type": "integer", "description": "Timeout in seconds for sync execution."},
                    "async_mode": {"type": "boolean", "description": "Run in background and return task_id."},
                },
                "required": ["command"],
            },
        },
        # --- Cua Driver v0.84.0 Packed Desktop Surface ---
        {
            "type": "function",
            "name": "apps",
            "description": "List apps with visible windows ({}), select one for computer ({\"select\":PID}), or launch and select one ({\"launch\":\"Name\"}). Selecting an app ends the current view.",
            "parameters": {
                "type": "object",
                "properties": {
                    "select": {"type": "integer", "description": "PID of the app to select for computer."},
                    "launch": {"type": "string", "description": "App name, path, or AUMID to launch and select."},
                },
            },
        },
        {
            "type": "function",
            "name": "computer",
            "description": "Observe and control the app selected with apps (WGC live capture + single-use view). Start with {}. Send up to 12 actions in {\"view\":N,\"actions\":[...]} using row, name, or point [x,y]. Actions: click, double_click, right_click, type, set, insert, key, shortcut, scroll, drag, hover, expect. Pass {\"stop\":true} to clear selection.",
            "parameters": {
                "type": "object",
                "properties": {
                    "view": {"type": "integer", "description": "Single-use view ID from the preceding computer observation."},
                    "actions": {
                        "type": "array",
                        "maxItems": 12,
                        "items": {"type": "object"},
                        "description": "Up to 12 ordered actions (click, double_click, right_click, type, set, insert, key, shortcut, scroll, drag, hover, expect).",
                    },
                    "query": {"type": "string", "description": "Filter returned controls by substring (a|b for OR)."},
                    "image_only": {"type": "boolean", "description": "Return screenshot without accessibility rows."},
                    "window": {"type": "integer", "description": "Switch to a specific window_id of the selected app (pass without actions)."},
                    "wait_for": {"type": "string", "enum": ["change", "window"]},
                    "wait_ms": {"type": "integer"},
                    "replay": {"type": "boolean"},
                    "stop": {"type": "boolean"},
                },
            },
        },
        {
            "type": "function",
            "name": "browser",
            "description": "Inspect and act on web pages via Chromium CDP. action names one tool (get_browser_state, browser_prepare, browser_navigate, browser_click, browser_type, browser_select, browser_dialog, browser_set_input_files, browser_download, browser_pointer, browser_motion_policy, page) and arguments holds its input.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "page", "get_browser_state", "browser_prepare", "browser_navigate",
                            "browser_motion_policy", "browser_click", "browser_type", "browser_select",
                            "browser_dialog", "browser_set_input_files", "browser_download", "browser_pointer",
                        ],
                    },
                    "arguments": {"type": "object"},
                },
                "required": ["action"],
            },
        },
        {
            "type": "function",
            "name": "recording",
            "description": "Record actions and screenshots (start_recording, stop_recording, get_recording_state) only when requested.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start_recording", "stop_recording", "get_recording_state"],
                    },
                    "arguments": {"type": "object"},
                },
                "required": ["action"],
            },
        },
        {
            "type": "function",
            "name": "run_script",
            "description": "Run sandboxed async JavaScript over the cua API when a flow needs loops, branches, retries, or cross-window reads in one call.",
            "parameters": {
                "type": "object",
                "properties": {
                    "script": {"type": "string"},
                    "session": {"type": "string"},
                },
                "required": ["script"],
            },
        },
        {
            "type": "function",
            "name": "clipboard_read",
            "description": "Read clipboard text directly without Ctrl+C.",
            "parameters": {"type": "object", "properties": {"include_text": {"type": "boolean"}}},
        },
        {
            "type": "function",
            "name": "clipboard_write",
            "description": "Write text directly to the system clipboard.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    ]


class InteractionsAgentLoop:
    """Runs multi-turn Gemini Interactions API tool loops locally."""

    def __init__(
        self,
        *,
        env_tools: LocalEnvironmentToolset,
        cua: CuaDriverAdapter,
        policy: PolicyEngine,
        model: str = "gemini-4-hydrogen",
    ):
        self.env_tools = env_tools
        self.cua = cua
        self.policy = policy
        self.model = model

    @staticmethod
    def _format_function_result(res: dict[str, Any]) -> Any:
        media_b64 = res.get("mediaBase64")
        if res.get("is_media") and isinstance(media_b64, str) and media_b64:
            media_kind = str(res.get("media_kind") or "image")
            if media_kind not in ("image", "video", "audio", "document"):
                media_kind = "document"
            mime_type = str(res.get("mime_type") or "application/octet-stream")
            meta = {k: v for k, v in res.items() if k != "mediaBase64"}
            return [
                {"type": "text", "text": json.dumps(meta, ensure_ascii=False)},
                {"type": media_kind, "data": media_b64, "mime_type": mime_type},
            ]
        images = res.get("images") if isinstance(res.get("images"), list) else []
        b64 = res.get("screenshot") or res.get("screenshotBase64")
        if not images and isinstance(b64, str) and b64:
            images = [{"mime_type": "image/png", "data_base64": b64}]
        if not images:
            return res
        meta = {k: v for k, v in res.items() if k not in ("images", "screenshot", "screenshotBase64")}
        parts: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(meta, ensure_ascii=False)}]
        for img in images:
            data = img.get("data_base64")
            if data:
                parts.append({"type": "image", "data": data, "mime_type": img.get("mime_type", "image/png")})
        return parts

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        decision, conf = self.policy.evaluate(name, args)
        if decision == Decision.ASK_USER and conf is not None:
            return {
                "status": "confirmation_required",
                "tool_confirmation": conf.model_dump(),
            }
        if decision == Decision.DENY:
            return {"status": "error", "error": f"Tool '{name}' denied by safety policy."}

        if name == "ReadFile":
            return self.env_tools.read_file(
                path=args.get("path", ""),
                start_line=args.get("start_line"),
                end_line=args.get("end_line"),
            )
        if name == "EditFile":
            return self.env_tools.edit_file(
                path=args.get("path", ""),
                old_string=args.get("old_string", ""),
                new_string=args.get("new_string", ""),
            )
        if name == "WriteFile":
            return self.env_tools.write_file(
                path=args.get("path", ""),
                content=args.get("content", ""),
            )
        if name == "Execute":
            return self.env_tools.execute(
                command=args.get("command", ""),
                timeout=args.get("timeout"),
                async_mode=bool(args.get("async_mode", False)),
            )
        return self.cua.call_tool(name, args)

    def run(
        self,
        prompt: str,
        *,
        previous_interaction_id: str | None = None,
        max_turns: int = 8,
        system_instruction: str | None = None,
    ) -> dict[str, Any]:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            return {
                "status": "error",
                "error": "GEMINI_API_KEY environment variable is not set.",
            }

        client = genai.Client(api_key=api_key)
        tools = build_tool_declarations()
        sys_inst = system_instruction or (
            "You control a Windows workstation via cua-driver v0.84.0 (MIT) and Google ADK EnvironmentToolset "
            "(ReadFile, EditFile, WriteFile, Execute). Follow the official packed loop: "
            "1) Prefer ReadFile/EditFile/WriteFile/Execute for files and shell tasks. "
            "2) For GUI apps, call apps({}) to list windows, apps({\"select\":PID}) or apps({\"launch\":\"Name\"}) to pick the target, "
            "then computer({}) for a screenshot, numbered controls, and a single-use view ID. "
            "3) Batch all known actions (up to 12) in one computer({\"view\":N,\"actions\":[...]}) call using row, name, or point [x,y]; "
            "avoid single-step round trips and verify outcomes at checkpoints. "
            "4) Use browser({\"action\":...,\"arguments\":...}) for Chromium CDP pages, and run_script for loops/branches. "
            "5) Keep background delivery as default and call computer({\"stop\":true}) when finished."
        )

        current_input: Any = prompt
        prev_id = previous_interaction_id
        tool_trace: list[dict[str, Any]] = []
        final_text = ""

        for _turn in range(max_turns):
            kwargs: dict[str, Any] = {
                "model": self.model,
                "input": current_input,
                "tools": tools,
                "system_instruction": sys_inst,
            }
            if prev_id:
                kwargs["previous_interaction_id"] = prev_id

            interaction = client.interactions.create(**kwargs)
            prev_id = getattr(interaction, "id", None)
            steps = getattr(interaction, "steps", None) or []

            pending_calls = [s for s in steps if getattr(s, "type", None) == "function_call"]
            for s in steps:
                if getattr(s, "type", None) == "model_output":
                    for c in (getattr(s, "content", None) or []):
                        if getattr(c, "type", None) == "text" and getattr(c, "text", None):
                            final_text += c.text

            if not pending_calls:
                break

            results_input: list[dict[str, Any]] = []
            for call in pending_calls:
                cname = getattr(call, "name", "")
                cargs = getattr(call, "arguments", None) or {}
                cid = getattr(call, "id", "")
                res = self._dispatch_tool(cname, cargs)
                formatted_res = self._format_function_result(res)
                clean_trace_res = {k: v for k, v in res.items() if k not in ("images", "screenshot", "screenshotBase64")} if isinstance(res, dict) else res
                tool_trace.append({"tool": cname, "arguments": cargs, "result": clean_trace_res})
                results_input.append({
                    "type": "function_result",
                    "call_id": cid,
                    "name": cname,
                    "result": formatted_res,
                })
            current_input = results_input

        return {
            "status": "ok",
            "interaction_id": prev_id,
            "output_text": final_text,
            "tool_trace": tool_trace,
        }
