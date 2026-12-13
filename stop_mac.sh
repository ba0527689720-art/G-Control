#!/usr/bin/env bash
set -euo pipefail
PORT="${1:-9988}"
PIDS="$(lsof -tiTCP:${PORT} -sTCP:LISTEN || true)"
if [ -n "$PIDS" ]; then
  echo "Stopping server on port ${PORT} (PIDs: $PIDS)..."
  kill $PIDS || true
  sleep 1
  REMAIN="$(lsof -tiTCP:${PORT} -sTCP:LISTEN || true)"
  if [ -n "$REMAIN" ]; then
    kill -9 $REMAIN || true
  fi
  echo "Stopped."
else
  echo "No listener found on port ${PORT}."
fi
