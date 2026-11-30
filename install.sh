#!/usr/bin/env bash
# SVC installer (Linux). Find a Python 3.10+ and hand off to the wizard.
set -euo pipefail
cd "$(dirname "$0")"
PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
    PY="$c"
    break
  fi
done
if [ -z "$PY" ]; then
  echo "[svc] no Python 3.10+ found on PATH. Install one and re-run." >&2
  exit 1
fi
exec "$PY" svc/install.py "$@"
