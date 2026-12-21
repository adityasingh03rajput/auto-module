#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
echo "Cloud mode needs the init key in cloud-key.txt beside bridge.py (or SCREENAGENT_CLOUD_KEY),"
echo "and the generator page open with the Cloud Host Agent panel connected with the same key."
if command -v python3 >/dev/null 2>&1; then
  exec python3 bridge.py --cloud --mqtt "$@"
else
  echo "Python 3 was not found. Install it (e.g. apt install python3 / brew install python) and run again."
  exit 1
fi
