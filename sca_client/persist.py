"""Persist pairing across restarts: license code + broker, saved next to
the client (project folder when running from source, beside the EXE when
frozen). Load on startup for auto sign-in; cleared on logout. This file
contains your license code - treat it like a password, keep it private.
"""

import json
import os
import sys
import time


def state_path():
    env = os.environ.get("SCREENAGENT_STATE", "").strip()
    if env:
        return env
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "screen-share-state.json")


def load_pair():
    try:
        with open(state_path(), "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        code = "".join(c for c in str(d.get("code") or "").upper() if c.isalnum())
        if len(code) >= 8:
            return {"code": code, "broker": str(d.get("broker") or "")}
    except Exception:
        pass
    return None


def save_pair(code_norm, broker=""):
    try:
        p = state_path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"code": code_norm, "broker": broker or "",
                       "savedAt": int(time.time())}, f)
        os.replace(tmp, p)
    except Exception:
        pass


def clear_pair():
    try:
        os.unlink(state_path())
    except Exception:
        pass
