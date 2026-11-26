#!/usr/bin/env bash
set -euo pipefail

PORT_VAL="${PEAKCUT_PORT:-${PORT:-8765}}"
export PEAKCUT_HOST="${PEAKCUT_HOST:-0.0.0.0}"
export PEAKCUT_KEEP_SOURCE="${PEAKCUT_KEEP_SOURCE:-0}"
export PEAKCUT_TIDY="${PEAKCUT_TIDY:-1}"

python -m studio.server &
SERVER_PID=$!

cleanup() {
  kill "$SERVER_PID" "${UPLOADER_PID:-}" "${HUNTER_PID:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 60); do
  if python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT_VAL}/healthz', timeout=2)" 2>/dev/null; then
    break
  fi
  kill -0 "$SERVER_PID" 2>/dev/null || wait "$SERVER_PID"
  sleep 2
done

python auto_uploader.py &
UPLOADER_PID=$!

python viral_hunter.py &
HUNTER_PID=$!

wait "$SERVER_PID"
