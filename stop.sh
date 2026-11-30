#!/usr/bin/env bash
# Stop the SVC companion (kills its process tree; the servers are children).
set -euo pipefail
cd "$(dirname "$0")"
[ -f runtime/companion.pid ] || { echo "[svc] not running (no runtime/companion.pid)"; exit 0; }
PID="$(cat runtime/companion.pid)"
if [ -n "${PID}" ] && kill -0 "$PID" 2>/dev/null; then
  # kill the whole group (the companion is the group leader it created)
  kill -- "-$PID" 2>/dev/null || kill "$PID" 2>/dev/null || true
fi
rm -f runtime/companion.pid
echo "[svc] stopped (pid $PID)"
