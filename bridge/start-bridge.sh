#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if command -v python3 >/dev/null 2>&1; then
  exec python3 bridge.py "$@"
else
  echo "Python 3 was not found. Install it (e.g. apt install python3 / brew install python) and run again."
  exit 1
fi
