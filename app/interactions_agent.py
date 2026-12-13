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
        # --- Cua Driver official surface (no standalone screenshot tool) ---
        {
            "type": "function",
            "name": "list_windows",
            "description": "List open desktop windows with pid and window_id via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pid": {"type": "integer"},
                    "on_screen_only": {"type": "boolean"},
                },
            },
        },
        {
            "type": "function",
            "name": "get_window_state",
            "description": "Observe a native window accessibility tree and/or capture via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pid": {"type": "integer"},
                    "window_id": {"type": "integer"},
                    "session": {"type": "string"},
                    "query": {"type": "string"},
                    "include_accessibility_tree": {"type": "boolean"},
                    "include_screenshot": {"type": "boolean"},
                    "tree_format": {"type": "string", "enum": ["markdown", "elements", "both"]},
                },
                "required": ["pid", "window_id"],
            },
        },
        {
            "type": "function",
            "name": "get_desktop_state",
            "description": "Capture the full primary display via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "session": {"type": "string"},
                    "screenshot_out_file": {"type": "string"},
                    "max_image_dimension": {"type": "integer"},
                },
            },
        },
        {
            "type": "function",
            "name": "zoom",
            "description": "Zoom into a window region (x1,y1 to x2,y2) at full resolution via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": "integer"},
                    "pid": {"type": "integer"},
                    "session": {"type": "string"},
                    "x1": {"type": "number"},
                    "y1": {"type": "number"},
                    "x2": {"type": "number"},
                    "y2": {"type": "number"},
                },
                "required": ["window_id", "x1", "y1", "x2", "y2"],
            },
        },
        {
            "type": "function",
            "name": "click",
            "description": "Click an element_token or coordinates in background/desktop target via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "object"},
                    "delivery_mode": {"type": "string", "enum": ["background", "foreground"]},
                    "element_token": {"type": "string"},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "session": {"type": "string"},
                },
            },
        },
        {
            "type": "function",
            "name": "type_text",
            "description": "Type text into a window/element via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "element_token": {"type": "string"},
                    "target": {"type": "object"},
                    "session": {"type": "string"},
                },
                "required": ["text"],
            },
        },
        {
            "type": "function",
            "name": "scroll",
            "description": "Scroll a window or desktop region via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "amount": {"type": "integer"},
                    "by": {"type": "string", "enum": ["line", "page"]},
                    "target": {"type": "object"},
                    "session": {"type": "string"},
                },
                "required": ["direction"],
            },
        },
        {
            "type": "function",
            "name": "get_browser_state",
            "description": "Bind or snapshot a Chromium browser tab via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pid": {"type": "integer"},
                    "window_id": {"type": "integer"},
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "snapshot_format": {"type": "string", "enum": ["dom_refs_v1", "semantic_v2"]},
                    "include_screenshot": {"type": "boolean"},
                    "session": {"type": "string"},
                },
            },
        },
        {
            "type": "function",
            "name": "browser_prepare",
            "description": "Attach cua-driver to a running Chromium window or isolated profile before browser actions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pid": {"type": "integer"},
                    "window_id": {"type": "integer"},
                    "strategy": {"type": "object"},
                    "profile": {"type": "object"},
                    "allow_launch": {"type": "boolean"},
                    "session": {"type": "string"},
                },
            },
        },
        {
            "type": "function",
            "name": "browser_navigate",
            "description": "Navigate an attached browser tab to an http/https URL via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "url": {"type": "string"},
                    "session": {"type": "string"},
                },
                "required": ["target_id", "tab_id", "url"],
            },
        },
        {
            "type": "function",
            "name": "browser_click",
            "description": "Click a semantic page ref in an exactly-bound browser tab via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "ref": {"type": "string"},
                    "session": {"type": "string"},
                },
                "required": ["target_id", "tab_id"],
            },
        },
        {
            "type": "function",
            "name": "browser_type",
            "description": "Type into a semantic page ref in an exactly-bound browser tab via cua-driver.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "ref": {"type": "string"},
                    "text": {"type": "string"},
                    "replace": {"type": "boolean"},
                    "session": {"type": "string"},
                },
                "required": ["target_id", "tab_id", "ref", "text"],
            },
        },
        {
            "type": "function",
            "name": "browser_set_input_files",
            "description": "Assign 1 to 32 absolute local files to a <input type=file> semantic ref via CDP.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_id": {"type": "string"},
                    "tab_id": {"type": "string"},
                    "ref": {"type": "string"},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "session": {"type": "string"},
                },
                "required": ["target_id", "tab_id", "ref", "files"],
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
            "You control a Windows workstation via cua-driver (MIT) and Google ADK EnvironmentToolset "
            "(ReadFile, EditFile, WriteFile, Execute). Prefer ReadFile/EditFile over shell cat/sed, "
            "and always use background cua-driver window/browser actions before foreground escalation."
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
