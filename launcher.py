# -*- coding: utf-8 -*-
"""Clean package-safe entry point for PyInstaller executable builds."""

from __future__ import annotations

import json
import multiprocessing
import sys
import urllib.parse
import urllib.request


def _fast_handle_toast_uri(uri_str: str) -> int:
    try:
        parsed = urllib.parse.urlparse(str(uri_str or "").strip())
        qs = urllib.parse.parse_qs(parsed.query)
        port_raw = (qs.get("port") or [""])[0]
        if str(port_raw).isdigit():
            port = int(port_raw)
        else:
            from app.config import load_config
            port = int(load_config().port)
        action_host = (parsed.netloc or parsed.path.strip("/") or "").strip().lower()
        if action_host == "confirm":
            cid = str((qs.get("id") or [""])[0] or "").strip()
            conf_raw = str((qs.get("confirmed") or ["0"])[0] or "").strip().lower()
            confirmed = conf_raw in ("1", "true", "yes")
            if cid:
                payload = json.dumps({
                    "action": "confirm_action",
                    "confirmation_id": cid,
                    "confirmed": confirmed,
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/ui/control",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3.5) as _resp:
                    _resp.read()
            return 0
        if action_host == "open":
            from app.desktop import _wake_existing_instance
            _wake_existing_instance(port)
            return 0
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    if "--toast-uri" in sys.argv[1:]:
        idx = sys.argv.index("--toast-uri")
        uri_val = sys.argv[idx + 1] if (idx + 1) < len(sys.argv) else ""
        sys.exit(_fast_handle_toast_uri(uri_val))

    from app.config import configure_system_ssl

    configure_system_ssl()

    from app.desktop import main

    sys.exit(main())
