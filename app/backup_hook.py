# -*- coding: utf-8 -*-
"""Automatic pre-edit / pre-write timestamped backup hook (user-mandated extension)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class BackupHook:
    """Creates timestamped snapshots before any EditFile or WriteFile modifies an existing file."""

    def __init__(self, backups_dir: Path):
        self.backups_dir = Path(backups_dir).resolve()
        self.snapshots_dir = self.backups_dir
        self.index_file = self.backups_dir / "backup_index.jsonl"
        self._lock = threading.Lock()
        self.backups_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _folder_dir_name(parent_dir: Path) -> str:
        raw = str(parent_dir.resolve())
        norm = raw.replace(":\\", "__").replace(":/", "__").replace("\\", "__").replace("/", "__")
        cleaned = re.sub(r"[^A-Za-z0-9._\-\u0590-\u05FF]+", "_", norm).strip("_")
        if not cleaned:
            cleaned = "root"
        if len(cleaned) <= 100:
            return cleaned
        digest = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:8]
        tail = cleaned[-88:].lstrip("_")
        return f"{tail}__{digest}"

    @staticmethod
    def _safe_slug(target_path: Path) -> str:
        name = target_path.name or "file"
        slug = re.sub(r"[^A-Za-z0-9._\-\u0590-\u05FF]+", "_", name).strip("_") or "file"
        return slug[-80:] if len(slug) > 80 else slug

    @staticmethod
    def _sha256_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def before_modify(self, target_path: Path, tool_name: str, reason: str = "") -> dict[str, Any]:
        """Pre-tool hook: snapshots existing file before modification."""
        resolved = Path(target_path).resolve()
        if not resolved.exists():
            return {
                "backed_up": False,
                "skipped": True,
                "reason": "new_file",
                "original_path": str(resolved),
            }
        if not resolved.is_file():
            raise ValueError(f"Target path exists and is not a regular file: {resolved}")

        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M%S_%f")
        backup_id = f"bak_{stamp}_{uuid.uuid4().hex[:8]}"
        folder_name = self._folder_dir_name(resolved.parent)
        folder_dir = self.backups_dir / folder_name
        safe_name = self._safe_slug(resolved)
        backup_path = folder_dir / f"{stamp}__{safe_name}.bak"

        with self._lock:
            folder_dir.mkdir(parents=True, exist_ok=True)
            raw_bytes = resolved.read_bytes()
            shutil.copy2(resolved, backup_path)
            sha256 = self._sha256_bytes(raw_bytes)
            entry = {
                "backup_id": backup_id,
                "timestamp_utc": now.isoformat(),
                "tool": tool_name,
                "reason": reason,
                "source_dir": str(resolved.parent),
                "backup_folder": folder_name,
                "original_path": str(resolved),
                "backup_path": str(backup_path),
                "size_bytes": len(raw_bytes),
                "sha256": sha256,
            }
            with open(self.index_file, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        return {
            "backed_up": True,
            "skipped": False,
            **entry,
        }

    def list_backups(self, target_path: str | Path | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if not self.index_file.exists():
            return []
        target_resolved = str(Path(target_path).resolve()).lower() if target_path else None
        entries: list[dict[str, Any]] = []
        with self._lock:
            for line in self.index_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if target_resolved and str(item.get("original_path", "")).lower() != target_resolved:
                    continue
                entries.append(item)
        return list(reversed(entries[-limit:]))

    def restore_backup(
        self,
        *,
        path: str | Path | None = None,
        backup_id: str | None = None,
    ) -> dict[str, Any]:
        entries = self.list_backups(target_path=path, limit=500)
        chosen: dict[str, Any] | None = None
        if backup_id:
            for item in entries:
                if item.get("backup_id") == backup_id:
                    chosen = item
                    break
        elif entries:
            chosen = entries[0]

        if not chosen:
            return {"status": "error", "error": "No matching backup snapshot found."}

        bak_file = Path(chosen["backup_path"])
        orig_file = Path(chosen["original_path"])
        if not bak_file.exists():
            return {"status": "error", "error": f"Backup file missing: {bak_file}"}

        pre_restore = None
        if orig_file.exists():
            pre_restore = self.before_modify(orig_file, tool_name="RestoreBackup", reason=f"before restoring {chosen['backup_id']}")

        orig_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bak_file, orig_file)
        return {
            "status": "ok",
            "restored_path": str(orig_file),
            "restored_from": chosen,
            "pre_restore_backup": pre_restore,
        }
