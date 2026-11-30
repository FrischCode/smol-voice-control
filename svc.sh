#!/usr/bin/env bash
# Start the SVC companion (Windows: use svc.bat).
set -euo pipefail
cd "$(dirname "$0")"
export SVC_ROOT="$PWD"
# The cpu-portable prebuild keeps its shared libraries next to the binaries
# (flat layout) — make them findable (a no-op when already resolvable).
if [ -d runtime/audiocpp ]; then
  export LD_LIBRARY_PATH="$PWD/runtime/audiocpp${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
if [ ! -x runtime/venv/bin/python ]; then
  echo "[svc] not installed yet - run ./install.sh first" >&2
  exit 1
fi
exec runtime/venv/bin/python svc/companion.py "$@"
