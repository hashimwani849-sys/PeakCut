#!/usr/bin/env bash
set -euo pipefail

PORT_VAL="${PEAKCUT_PORT:-${PORT:-8765}}"
export PEAKCUT_HOST="${PEAKCUT_HOST:-0.0.0.0}"
export PEAKCUT_JOB_WORKERS="${PEAKCUT_JOB_WORKERS:-1}"
export PEAKCUT_MAX_LIVE="${PEAKCUT_MAX_LIVE:-1}"
export PEAKCUT_LIVE_RENDER_WORKERS="${PEAKCUT_LIVE_RENDER_WORKERS:-1}"
export PEAKCUT_MAX_LIVE_HOURS="${PEAKCUT_MAX_LIVE_HOURS:-2}"
export PEAKCUT_REQUEST_THREADS="${PEAKCUT_REQUEST_THREADS:-16}"
export PEAKCUT_BUSY_CPU="${PEAKCUT_BUSY_CPU:-80}"
export PEAKCUT_KEEP_SOURCE="${PEAKCUT_KEEP_SOURCE:-0}"
export PEAKCUT_TIDY="${PEAKCUT_TIDY:-1}"

python -m studio.server &
SERVER_PID=$!

cleanup() {
  kill "$SERVER_PID" "${UPLOADER_PID:-}" "${HUNTER_PID:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 60); do
  if python -c "import os, urllib.request; p = os.environ.get('PEAKCUT_PORT') or os.environ.get('PORT') or '8765'; urllib.request.urlopen(f'http://127.0.0.1:{p}/healthz', timeout=2)" 2>/dev/null; then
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
