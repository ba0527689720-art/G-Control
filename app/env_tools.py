# -*- coding: utf-8 -*-
"""Google ADK EnvironmentToolset implementation + automatic BackupHook.

Cross-platform implementation supporting Windows, macOS, and Linux:
- ReadFile(path, start_line, end_line)
- EditFile(path, old_string, new_string)
- WriteFile(path, content, overwrite_approved)
- Execute(command, timeout, cwd, async_mode)
Plus helpers: list_dir, find_files, grep_search, manage_task (including send_input).
"""

from __future__ import annotations

import base64
import fnmatch
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backup_hook import BackupHook

DEFAULT_TIMEOUT = 30
MAX_OUTPUT_CHARS = 30_000
MAX_MEDIA_BYTES = 30 * 1024 * 1024

MEDIA_TYPE_MAP: dict[str, tuple[str, str]] = {
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".webp": ("image", "image/webp"),
    ".gif": ("image", "image/gif"),
    ".bmp": ("image", "image/bmp"),
    ".mp4": ("video", "video/mp4"),
    ".mov": ("video", "video/quicktime"),
    ".avi": ("video", "video/x-msvideo"),
    ".mkv": ("video", "video/x-matroska"),
    ".webm": ("video", "video/webm"),
    ".mpeg": ("video", "video/mpeg"),
    ".mpg": ("video", "video/mpeg"),
    ".mp3": ("audio", "audio/mp3"),
    ".wav": ("audio", "audio/wav"),
    ".ogg": ("audio", "audio/ogg"),
    ".m4a": ("audio", "audio/aac"),
    ".aac": ("audio", "audio/aac"),
    ".flac": ("audio", "audio/flac"),
    ".aiff": ("audio", "audio/aiff"),
    ".pdf": ("document", "application/pdf"),
}


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (truncated to {limit} chars)"


def _win_hidden_subprocess_kwargs() -> dict[str, Any]:
    """Prevent console subprocesses from flashing a window or stealing foreground focus on Windows."""
    if sys.platform != "win32":
        return {}
    kw: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kw["startupinfo"] = si
    except Exception:
        pass
    return kw


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate a process and all its children cleanly on Windows, macOS, and Linux."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
            **_win_hidden_subprocess_kwargs(),
        )
    else:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            deadline = time.time() + 1.5
            while time.time() < deadline and proc.poll() is None:
                time.sleep(0.05)
            if proc.poll() is None:
                os.killpg(pgid, signal.SIGKILL)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


@dataclass
class BackgroundTask:
    task_id: str
    command: str
    cwd: str
    process: subprocess.Popen[str]
    started_at: float = field(default_factory=time.time)
    stdout_chunks: list[str] = field(default_factory=list)
    stderr_chunks: list[str] = field(default_factory=list)
    exit_code: int | None = None
    finished_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)


class LocalEnvironmentToolset:
    """Implements Google ADK EnvironmentToolset contracts + pre-write/edit BackupHook."""

    def __init__(
        self,
        *,
        workspace_dir: Path,
        backup_hook: BackupHook,
        default_timeout: int = DEFAULT_TIMEOUT,
        max_output_chars: int = MAX_OUTPUT_CHARS,
        allow_outside_workspace: bool = True,
    ):
        self.workspace_dir = Path(workspace_dir).resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.backup_hook = backup_hook
        self.default_timeout = default_timeout
        self.max_output_chars = max_output_chars
        self.allow_outside_workspace = allow_outside_workspace
        self._tasks: dict[str, BackgroundTask] = {}
        self._tasks_lock = threading.Lock()

    def resolve_path(self, path: str | Path) -> Path:
        raw = os.path.expanduser(os.path.expandvars(str(path).strip()))
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self.workspace_dir / candidate
        resolved = candidate.resolve()
        if not self.allow_outside_workspace and not resolved.is_relative_to(self.workspace_dir):
            raise ValueError(f"Path escapes workspace directory: {path}")
        return resolved

    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        line_numbers: bool = True,
    ) -> dict[str, Any]:
        if not path:
            return {"status": "error", "error": "`path` is required."}
        for name, val in (("start_line", start_line), ("end_line", end_line)):
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 0):
                return {"status": "error", "error": f"`{name}` must be a non-negative integer if provided."}

        try:
            resolved = self.resolve_path(path)
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

        if not resolved.exists():
            return {"status": "error", "error": f"File not found: {path}"}
        if resolved.is_dir():
            return self.list_dir(str(resolved))

        ext = resolved.suffix.lower()
        if start_line is None and end_line is None and ext in MEDIA_TYPE_MAP:
            media_kind, mime_type = MEDIA_TYPE_MAP[ext]
            try:
                size_bytes = resolved.stat().st_size
                if size_bytes > MAX_MEDIA_BYTES:
                    return {
                        "status": "error",
                        "error": f"Media file '{resolved.name}' ({size_bytes / (1024 * 1024):.1f} MB) exceeds max relay transfer size ({MAX_MEDIA_BYTES // (1024 * 1024)} MB).",
                    }
                data = resolved.read_bytes()
                b64 = base64.b64encode(data).decode("ascii")
                return {
                    "status": "ok",
                    "path": str(resolved),
                    "filename": resolved.name,
                    "extension": ext,
                    "size": len(data),
                    "is_media": True,
                    "media_kind": media_kind,
                    "mime_type": mime_type,
                    "mediaBase64": b64,
                }
            except Exception as exc:
                return {"status": "error", "error": str(exc)}

        try:
            data = resolved.read_bytes()
            text = data.decode("utf-8", errors="replace")
            if not line_numbers and start_line is None and end_line is None:
                return {
                    "status": "ok",
                    "path": str(resolved),
                    "size": len(data),
                    "content": _truncate(text, self.max_output_chars),
                }

            lines = text.splitlines(keepends=True)
            total = len(lines)

            start = max(1, start_line or 1)
            eff_end = None if (end_line is None or end_line == 0) else end_line
            end = total if eff_end is None else min(total, eff_end)

            if total == 0 and start == 1:
                return {"status": "ok", "path": str(resolved), "size": 0, "content": "", "total_lines": 0}
            if start > total:
                return {
                    "status": "error",
                    "error": f"`start_line` {start} exceeds file length ({total} lines).",
                    "total_lines": total,
                }
            if start > end:
                return {
                    "status": "error",
                    "error": f"`start_line` ({start}) is after `end_line` ({end}).",
                    "total_lines": total,
                }

            selected = lines[start - 1 : end]
            numbered = "".join(f"{start + idx:6d}\t{line}" for idx, line in enumerate(selected))
            content = _truncate(numbered, self.max_output_chars)
            result: dict[str, Any] = {
                "status": "ok",
                "path": str(resolved),
                "size": len(data),
                "content": content,
            }
            if start > 1 or end < total or len(numbered) > self.max_output_chars:
                result["total_lines"] = total
            return result
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    def list_dir(self, path: str = ".") -> dict[str, Any]:
        try:
            resolved = self.resolve_path(path)
            if not resolved.exists():
                return {"status": "error", "error": f"Directory not found: {path}"}
            if not resolved.is_dir():
                return {"status": "error", "error": f"Not a directory: {path}"}
            items = []
            with os.scandir(resolved) as it:
                entries_raw = list(it)
            entries_raw.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
            for entry in entries_raw:
                try:
                    is_d = entry.is_dir(follow_symlinks=False)
                    sz = 0 if is_d else entry.stat(follow_symlinks=False).st_size
                except OSError:
                    is_d = False
                    sz = 0
                items.append({
                    "name": entry.name,
                    "path": entry.path,
                    "is_dir": is_d,
                    "size_bytes": sz,
                })
            return {"status": "ok", "path": str(resolved), "entries": items, "count": len(items)}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    def find_files(self, pattern: str = "*", path: str = ".", max_results: int = 200) -> dict[str, Any]:
        try:
            root = self.resolve_path(path)
            if not root.exists():
                return {"status": "error", "error": f"Directory not found: {path}"}
            matches: list[str] = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in (".git", ".venv", "node_modules", "__pycache__", "backups")]
                for fname in filenames:
                    if fnmatch.fnmatch(fname, pattern):
                        matches.append(str(Path(dirpath) / fname))
                        if len(matches) >= max_results:
                            return {"status": "ok", "root": str(root), "matches": matches, "truncated": True}
            return {"status": "ok", "root": str(root), "matches": matches, "truncated": False}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    def grep_search(
        self,
        query: str,
        path: str = ".",
        file_filter: str | None = None,
        max_matches: int = 100,
    ) -> dict[str, Any]:
        if not query:
            return {"status": "error", "error": "`query` is required."}
        try:
            root = self.resolve_path(path)
            regex = re.compile(query)
            hits: list[dict[str, Any]] = []
            targets = [root] if root.is_file() else []
            if root.is_dir():
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if d not in (".git", ".venv", "node_modules", "__pycache__", "backups")]
                    for fn in filenames:
                        if file_filter and not fnmatch.fnmatch(fn, file_filter):
                            continue
                        targets.append(Path(dirpath) / fn)
            for fpath in targets:
                try:
                    raw = fpath.read_bytes()
                    if b"\x00" in raw[:4096]:
                        continue
                    for idx, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
                        if regex.search(line):
                            hits.append({"path": str(fpath), "line": idx, "text": line[:300]})
                            if len(hits) >= max_matches:
                                return {"status": "ok", "matches": hits, "truncated": True}
                except Exception:
                    continue
            return {"status": "ok", "matches": hits, "truncated": False}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    def edit_file(self, path: str, old_string: str, new_string: str) -> dict[str, Any]:
        if not path:
            return {"status": "error", "error": "`path` is required."}
        if not old_string:
            return {
                "status": "error",
                "error": "`old_string` cannot be empty. To create a new file, use WriteFile.",
            }

        try:
            resolved = self.resolve_path(path)
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

        if not resolved.exists():
            return {"status": "error", "error": f"File not found: {path}"}

        try:
            data_bytes = resolved.read_bytes()
            content = data_bytes.decode("utf-8", errors="surrogateescape")
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

        normalized_old = old_string.replace("\r\n", "\n")
        parts = normalized_old.split("\n")
        pattern = r"\r?\n".join(re.escape(part) for part in parts)
        matches = re.findall(pattern, content)
        count = len(matches)
        if count == 0:
            return {
                "status": "error",
                "error": "`old_string` not found in the file. Read the file to verify exact content.",
            }
        if count > 1:
            return {
                "status": "error",
                "error": f"`old_string` matched {count} times in the file. Include more surrounding context so it matches exactly once.",
            }

        try:
            new_content = re.sub(pattern, lambda _m: new_string, content, count=1)
            encoded = new_content.encode("utf-8", errors="surrogateescape")
        except UnicodeEncodeError:
            return {
                "status": "error",
                "error": "`new_string` contains characters that cannot be encoded. The file was not modified.",
            }

        backup_info = self.backup_hook.before_modify(resolved, tool_name="EditFile", reason="surgical_edit")
        resolved.write_bytes(encoded)
        return {
            "status": "ok",
            "message": f"Edited {resolved}",
            "path": str(resolved),
            "backup": backup_info,
        }

    def write_file(
        self,
        path: str,
        content: str,
        *,
        overwrite_approved: bool = True,
    ) -> dict[str, Any]:
        if not path:
            return {"status": "error", "error": "`path` is required."}
        try:
            resolved = self.resolve_path(path)
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

        if resolved.exists() and not overwrite_approved:
            return {
                "status": "error",
                "error": f"File already exists ({resolved}) and overwrite_approved is False. Use EditFile or approve rewrite.",
            }

        backup_info = self.backup_hook.before_modify(resolved, tool_name="WriteFile", reason="write_or_approved_rewrite")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_bytes(content.encode("utf-8"))
        return {
            "status": "ok",
            "message": f"Wrote {resolved}",
            "path": str(resolved),
            "bytes_written": len(content.encode("utf-8")),
            "backup": backup_info,
        }

    def execute(
        self,
        command: str,
        *,
        timeout: int | float | None = None,
        cwd: str | None = None,
        async_mode: bool = False,
    ) -> dict[str, Any]:
        if not command or not command.strip():
            return {"status": "error", "error": "`command` is required."}

        try:
            work_dir = self.resolve_path(cwd) if cwd else self.workspace_dir
            if not work_dir.exists() or not work_dir.is_dir():
                return {"status": "error", "error": f"Working directory does not exist: {work_dir}"}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

        if async_mode:
            return self._start_async_task(command, work_dir)

        eff_timeout = float(timeout) if (timeout is not None and float(timeout) > 0) else float(self.default_timeout)
        t0 = time.time()
        popen_kwargs: dict[str, Any] = {
            "shell": True,
            "cwd": str(work_dir),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if sys.platform == "win32":
            popen_kwargs.update(_win_hidden_subprocess_kwargs())
        else:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(command, **popen_kwargs)
            timed_out = False
            try:
                stdout, stderr = proc.communicate(timeout=eff_timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_process_tree(proc)
                stdout, stderr = proc.communicate()

            elapsed_ms = int((time.time() - t0) * 1000)
            rc = proc.returncode if proc.returncode is not None else -1
            result: dict[str, Any] = {
                "status": "ok",
                "exit_code": rc,
                "exitCode": rc,
                "elapsed_ms": elapsed_ms,
                "durationMs": elapsed_ms,
                "cwd": str(work_dir),
            }
            if stdout:
                result["stdout"] = _truncate(stdout, self.max_output_chars)
            if stderr:
                result["stderr"] = _truncate(stderr, self.max_output_chars)
            if timed_out:
                result["status"] = "error"
                result["timed_out"] = True
                result["error"] = f"Command timed out after {eff_timeout}s."
            elif rc != 0:
                result["status"] = "error"
            return result
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    def _start_async_task(self, command: str, work_dir: Path) -> dict[str, Any]:
        task_id = f"task_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        popen_kwargs: dict[str, Any] = {
            "shell": True,
            "cwd": str(work_dir),
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if sys.platform == "win32":
            popen_kwargs.update(_win_hidden_subprocess_kwargs())
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(command, **popen_kwargs)
        task = BackgroundTask(task_id=task_id, command=command, cwd=str(work_dir), process=proc)
        with self._tasks_lock:
            self._tasks[task_id] = task

        def _pump(stream: Any, target_list: list[str]) -> None:
            try:
                for line in iter(stream.readline, ""):
                    with task._lock:
                        target_list.append(line)
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        def _waiter() -> None:
            rc = proc.wait()
            with task._lock:
                task.exit_code = rc
                task.finished_at = time.time()

        threading.Thread(target=_pump, args=(proc.stdout, task.stdout_chunks), daemon=True).start()
        threading.Thread(target=_pump, args=(proc.stderr, task.stderr_chunks), daemon=True).start()
        threading.Thread(target=_waiter, daemon=True).start()

        return {
            "status": "running",
            "task_id": task_id,
            "pid": proc.pid,
            "command": command,
            "cwd": str(work_dir),
        }

    def manage_task(
        self,
        task_id: str | None = None,
        action: str = "status",
        input_text: str | None = None,
    ) -> dict[str, Any]:
        if action == "list" or not task_id:
            with self._tasks_lock:
                items = []
                for t in self._tasks.values():
                    rc = t.process.poll()
                    items.append({
                        "task_id": t.task_id,
                        "pid": t.process.pid,
                        "running": rc is None,
                        "exit_code": rc,
                        "elapsed_sec": round((t.finished_at or time.time()) - t.started_at, 2),
                        "command": t.command,
                    })
                return {"status": "ok", "tasks": items}

        with self._tasks_lock:
            task = self._tasks.get(task_id)
        if not task:
            return {"status": "error", "error": f"Task not found: {task_id}"}

        if action == "kill":
            _kill_process_tree(task.process)
            rc = task.process.poll()
            return {"status": "ok", "task_id": task_id, "killed": True, "exit_code": rc}

        if action == "send_input":
            if task.process.poll() is not None:
                return {"status": "error", "error": f"Task {task_id} already finished."}
            if not task.process.stdin:
                return {"status": "error", "error": f"Task {task_id} stdin is not open."}
            try:
                text_to_send = "" if input_text is None else str(input_text)
                if not text_to_send.endswith("\n"):
                    text_to_send += "\n"
                task.process.stdin.write(text_to_send)
                task.process.stdin.flush()
                return {"status": "ok", "task_id": task_id, "sent": True}
            except Exception as exc:
                return {"status": "error", "error": str(exc)}

        rc = task.process.poll()
        with task._lock:
            stdout = "".join(task.stdout_chunks)
            stderr = "".join(task.stderr_chunks)
        resp: dict[str, Any] = {
            "status": "ok",
            "task_id": task_id,
            "pid": task.process.pid,
            "running": rc is None,
            "exit_code": rc,
            "elapsed_sec": round((task.finished_at or time.time()) - task.started_at, 2),
            "command": task.command,
        }
        if action in ("logs", "status"):
            resp["stdout"] = _truncate(stdout, self.max_output_chars)
            resp["stderr"] = _truncate(stderr, self.max_output_chars)
        return resp
