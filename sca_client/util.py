"""Small shared helpers: logging, subprocess runner, PNG size."""

import os
import struct
import subprocess

from . import state
from .state import BridgeError  # noqa: F401  (re-export for callers)


def log(*a):
    if state.QUIET_SETUP:
        return
    print("[bridge]", *a, flush=True)


def run(cmd, env_extra=None, timeout=40):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise BridgeError("required tool not found: %s" % cmd[0])
    except subprocess.TimeoutExpired:
        raise BridgeError("command timed out: %s" % cmd[0])
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip()
        raise BridgeError("%s failed: %s" % (cmd[0], err[:400] or ("exit %d" % p.returncode)))
    return (p.stdout or "").strip()


def png_size(path):
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", head[16:24])
            return int(w), int(h)
    except Exception:
        pass
    return None, None


# BridgeError lives in state.py to avoid an import cycle; alias it here too.
