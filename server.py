#!/usr/bin/env python3
# server.py — thin launcher for the sca_client package (v2).
# The implementation lives in sca_client/ (config, crypto, mqtt, desktop,
# cloud, relay, web, main). Run:
#   python server.py            -> HTTP client on http://127.0.0.1:8765/send
#   python server.py --code XXXX-XXXX-XXXX   -> pair with a license at startup
#   python -m sca_client        -> same thing
from sca_client.main import main

if __name__ == "__main__":
    main()
