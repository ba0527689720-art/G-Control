#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi

if ! .venv/bin/python -c "import webview, pydantic, mcp" >/dev/null 2>&1; then
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi

if [ "${1:-}" = "--headless" ]; then
  nohup .venv/bin/python -m app.server --port 9988 > logs/server_9988.log 2>&1 &
  echo "cua-control-server started in background (PID $!)"
else
  exec .venv/bin/python -m app.desktop --port 9988
fi
