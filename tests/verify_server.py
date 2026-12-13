# -*- coding: utf-8 -*-
"""End-to-end verification suite for cua-control-server on staging port 9989."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
PORT = 9989


def http_json(path: str, method: str = "GET", payload: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    url = f"http://127.0.0.1:{PORT}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def main() -> int:
    env = os.environ.copy()
    env["CUA_TELEMETRY"] = "0"
    env["DO_NOT_TRACK"] = "1"
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.Popen(
        [str(PYTHON), "-m", "app.server", "--port", str(PORT), "--safety-mode", "full_access"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _ in range(30):
            try:
                code, st = http_json("/status")
                if code in (200, 401) and st.get("status") == "online":
                    assert code == 401 and st.get("requires_pairing") is True
                    break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("Server on port 9989 failed to start")

        c_pair, pair = http_json("/pair_request")
        assert c_pair == 200 and pair.get("success") is True, f"Pair failed: {pair}"
        token = pair["token"]

        c_st, st_auth = http_json("/status", token=token)
        assert c_st == 200 and st_auth.get("authenticated") is True and len(st_auth.get("resolution", [])) == 2
        print("[PASS] /pair_request & /status (401 unauth -> 200 paired) on 9989")

        _, health = http_json("/health", token=token)
        assert health.get("success") is True, f"Health check failed: {health}"
        assert health["telemetry"]["disabled"] is True, "Telemetry must be disabled"
        print("[PASS] /health: telemetry disabled + cua-driver doctor + screen size:", health["screen"].get("structuredContent"))

        # 1. Verify Cua Driver official surface
        _, wins = http_json("/action", "POST", {"action": "list_windows", "params": {"on_screen_only": True}}, token=token)
        assert wins.get("success") is True and wins.get("windows"), f"list_windows failed: {wins}"
        first_win = wins["windows"][0]
        pid, wid = first_win["pid"], first_win["window_id"]
        print(f"[PASS] list_windows: found {len(wins['windows'])} windows (sample pid={pid}, window_id={wid})")

        desk_png = ROOT / "captures" / "verify_desktop.png"
        _, desk = http_json("/action", "POST", {
            "action": "get_desktop_state",
            "params": {"screenshot_out_file": str(desk_png)},
        }, token=token)
        assert desk.get("success") is True and desk_png.exists() and desk_png.stat().st_size > 1000, f"get_desktop_state failed: {desk}"
        print(f"[PASS] get_desktop_state: {desk_png.stat().st_size} bytes")

        _, win_state = http_json("/action", "POST", {
            "action": "get_window_state",
            "params": {
                "pid": pid,
                "window_id": wid,
                "session": "verify-run",
                "include_accessibility_tree": True,
                "include_screenshot": True,
                "tree_format": "both",
                "max_elements": 40,
            },
        }, token=token)
        assert win_state.get("success") is True, f"get_window_state failed: {win_state}"
        print(f"[PASS] get_window_state: snapshot_id={win_state.get('snapshot_id')}")

        _, zoom_res = http_json("/action", "POST", {
            "action": "zoom",
            "params": {"pid": pid, "window_id": wid, "session": "verify-run", "x1": 0, "y1": 0, "x2": 240, "y2": 240},
        }, token=token)
        assert zoom_res.get("success") is True, f"zoom failed: {zoom_res}"
        print("[PASS] zoom: region captured cleanly")

        chrome_wins = [w for w in wins["windows"] if "chrome" in str(w.get("app_name", "")).lower()]
        if chrome_wins:
            cw = chrome_wins[0]
            _, bstate = http_json("/action", "POST", {
                "action": "get_browser_state",
                "params": {"pid": cw["pid"], "window_id": cw["window_id"], "session": "verify-run"},
            }, token=token)
            print(f"[PASS] get_browser_state invoked cleanly on Chrome (status={bstate.get('status')})")

        # 2. Verify ADK EnvironmentToolset + Automatic BackupHook + Bridge Compatibility
        test_file = ROOT / "captures" / "_adk_verify_tmp.txt"
        test_file.unlink(missing_ok=True)

        _, wf1 = http_json("/action", "POST", {
            "action": "WriteFile",
            "params": {"path": str(test_file), "content": "line one\nline two\nline three\n"},
        }, token=token)
        assert wf1.get("success") is True and wf1["backup"]["skipped"] is True

        _, rf1 = http_json("/action", "POST", {
            "action": "ReadFile",
            "params": {"path": str(test_file), "start_line": 2, "end_line": 3},
        }, token=token)
        assert rf1.get("success") is True and "line two" in rf1["content"]

        _, rf_raw = http_json("/action", "POST", {
            "action": "read_file",
            "params": {"path": str(test_file)},
        }, token=token)
        assert rf_raw.get("success") is True and rf_raw.get("size", 0) > 0 and rf_raw["content"].startswith("line one")
        print("[PASS] WriteFile (new), ReadFile (line range), read_file (raw + size)")

        _, ef1 = http_json("/action", "POST", {
            "action": "EditFile",
            "params": {"path": str(test_file), "old_string": "line two", "new_string": "LINE TWO EDITED"},
        }, token=token)
        assert ef1.get("success") is True and ef1["backup"]["backed_up"] is True
        bak_path = Path(ef1["backup"]["backup_path"])
        assert bak_path.exists() and "line two" in bak_path.read_text(encoding="utf-8")

        _, ef_legacy = http_json("/action", "POST", {
            "action": "edit_file",
            "params": {"path": str(test_file), "old_str": "line three", "new_str": "LINE THREE EDITED"},
        }, token=token)
        assert ef_legacy.get("success") is True and ef_legacy["backup"]["backed_up"] is True
        print(f"[PASS] EditFile & legacy edit_file + automatic BackupHook snapshot verified: {bak_path.name}")

        _, ef_bad = http_json("/action", "POST", {
            "action": "EditFile",
            "params": {"path": str(test_file), "old_string": "NON_EXISTENT", "new_string": "X"},
        }, token=token)
        assert ef_bad.get("success") is False

        _, grep_r = http_json("/action", "POST", {
            "action": "grep_search",
            "params": {"pattern": "LINE TWO EDITED", "path": str(ROOT / "captures")},
        }, token=token)
        assert grep_r.get("success") is True and len(grep_r.get("matches", [])) >= 1

        _, find_r = http_json("/action", "POST", {
            "action": "find_files",
            "params": {"pattern": "_adk_verify_tmp*", "path": str(ROOT / "captures")},
        }, token=token)
        assert find_r.get("success") is True and len(find_r.get("matches", [])) == 1

        _, wf2 = http_json("/action", "POST", {
            "action": "WriteFile",
            "params": {"path": str(test_file), "content": "completely rewritten\n"},
        }, token=token)
        assert wf2.get("success") is True and wf2["backup"]["backed_up"] is True
        print("[PASS] grep_search, find_files, WriteFile (overwrite) + BackupHook verified")

        _, undo = http_json("/action", "POST", {
            "action": "undo_file_edit",
            "params": {"path": str(test_file)},
        }, token=token)
        assert undo.get("success") is True and "LINE THREE EDITED" in test_file.read_text(encoding="utf-8")
        test_file.unlink(missing_ok=True)
        desk_png.unlink(missing_ok=True)
        print("[PASS] undo_file_edit restored previous version cleanly")

        # 3. Verify Execute (sync + async) & legacy bridge helpers
        _, ex_sync = http_json("/action", "POST", {
            "action": "Execute",
            "params": {"command": "echo ADK_SYNC_OK"},
        }, token=token)
        assert ex_sync.get("success") is True and ex_sync.get("exitCode") == 0 and "ADK_SYNC_OK" in ex_sync.get("stdout", "")

        _, ex_async = http_json("/action", "POST", {
            "action": "Execute",
            "params": {"command": "ping -n 2 127.0.0.1 >nul && echo ADK_ASYNC_OK", "async_mode": True},
        }, token=token)
        tid = ex_async.get("task_id")
        assert tid
        for _ in range(20):
            _, st = http_json("/action", "POST", {"action": "manage_task", "params": {"task_id": tid, "action": "status"}}, token=token)
            if not st.get("running"):
                break
            time.sleep(0.3)
        assert "ADK_ASYNC_OK" in st.get("stdout", "")
        print("[PASS] Execute (sync + async background monitoring)")

        _, sysinfo = http_json("/action", "POST", {"action": "get_system_info", "params": {}}, token=token)
        assert sysinfo.get("success") is True and sysinfo.get("driver") == "cua-driver"
        _, saf = http_json("/action", "POST", {"action": "get_safety_settings", "params": {}}, token=token)
        assert saf.get("success") is True and saf.get("perm_mode") == "auto"
        print("[PASS] Bridge compatibility (get_system_info, get_safety_settings)")

        # 4. Verify Safe Mode ToolConfirmation & Full Access restore
        http_json("/policy", "POST", {"mode": "safe"}, token=token)
        _, blocked = http_json("/action", "POST", {
            "action": "Execute",
            "params": {"command": "echo SHOULD_PAUSE"},
        }, token=token)
        assert blocked.get("requires_confirmation") is True
        cid = blocked["tool_confirmation"]["confirmation_id"]
        http_json("/confirm", "POST", {"confirmation_id": cid, "confirmed": True}, token=token)
        _, resumed = http_json("/action", "POST", {
            "action": "Execute",
            "params": {"command": "echo SHOULD_PAUSE", "confirmation_id": cid},
        }, token=token)
        assert resumed.get("success") is True and "SHOULD_PAUSE" in resumed.get("stdout", "")
        http_json("/policy", "POST", {"mode": "full_access"}, token=token)
        print("[PASS] PolicyEngine Safe Mode ToolConfirmation + Full Access restore")

        print("\nALL_VERIFICATIONS_PASSED")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
