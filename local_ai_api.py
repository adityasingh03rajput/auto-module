#!/usr/bin/env python3
"""local_ai_api.py — give your LOCAL agent an AI API in one code.

The flow (Screen Share AI Agent stays the cloud side, your PC runs this):

    your local task
      -> this file calls the bridge on 127.0.0.1:8765
      -> bridge sends a signed prompt HERE to the generator page
      -> page asks Perchance's backend AI (server ticket / streaming)
      -> reply streams back to the bridge
      -> this file hands you the reply text (and screenshot/task results)

ONE code to set: API_CODE below = the bridge TOKEN printed by
ScreenAgentBridge.exe (or bridge.py) when it starts. It never changes
while that bridge window keeps running; restart the bridge and paste
the new TOKEN here. The bridge itself already holds the cloud init key
(from the exe's cloud-key.txt), so local scripts only need this TOKEN.

Requirements (once, then leave them running/open):
  * ScreenAgentBridge.exe running on this PC (keep its window open), and
  * the generator page open with Step 3 connected (paste the exe's
    setup lines into the page's Step-3 box once) — the page is the
    gateway to Perchance's AI, so if the page is closed, ask_ai() fails
    with a clear "page not connected" error.

Stdlib only. Python 3.8+.
"""

import base64
import json
import os
import urllib.error
import urllib.request

# ======================================================================
#  PUT YOUR SINGLE CODE HERE  (bridge TOKEN from the exe/bridge window)
# ======================================================================
API_CODE = os.environ.get("SCREENAGENT_API_CODE", "PASTE-BRIDGE-TOKEN-HERE")
BASE = "http://127.0.0.1:8765"
# ======================================================================


def _call(method, path, body=None, timeout=330):
    """One HTTP call to the local bridge. Returns parsed JSON dict."""
    url = BASE + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + API_CODE)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8"))
        except Exception:
            detail = {"error": "HTTP %s" % e.code}
        raise RuntimeError("bridge %s %s failed: %s" % (method, path, detail)) from e
    except urllib.error.URLError as e:
        raise RuntimeError(
            "cannot reach the bridge at %s — is ScreenAgentBridge.exe "
            "running on this PC? (%s)" % (BASE, e.reason)) from e


def ask_ai(prompt, mode="ticket", timeout=300):
    """Send a task/prompt to the AI here (Perchance backend) and return
    only the reply text. mode='ticket' = backend job, final reply;
    mode='direct' = page streams, text is assembled before returning.
    Raises RuntimeError with a human-readable reason on failure."""
    res = _call("POST", "/cloud/ask",
                {"instruction": prompt, "mode": mode, "timeout": timeout},
                timeout=timeout + 30)
    if not res.get("ok"):
        raise RuntimeError("AI side (page) did not answer: %s — is the "
                           "generator page open with Cloud connected?"
                           % (res.get("error") or res))
    return res.get("text") or ""


def bridge_status():
    """Is the cloud side up? -> {ok, cloud, code, pending, ...}"""
    return _call("GET", "/cloud/status", timeout=15)


def pc_status():
    """Local desktop status from the bridge (platform, screen size...)."""
    return _call("GET", "/status", timeout=15)


def pc_do(action, body=None):
    """Run a desktop action on THIS PC via the bridge.
    action in: screenshot, click, move, type, key, scroll, status.
    e.g. pc_do('click', {'x': 100, 'y': 200}); pc_do('type', {'text': 'hi'})"""
    return _call("POST", "/" + action, body or {}, timeout=60)


def pc_screenshot(save_to=None):
    """Screenshot this PC through the bridge. Returns the PNG bytes;
    also writes the file if save_to is given (e.g. 'shot.png')."""
    res = pc_do("screenshot", {})
    img = res.get("image") or ""
    if img.startswith("data:"):
        img = img.split(",", 1)[-1]
    raw = base64.b64decode(img) if img else b""
    if save_to and raw:
        with open(save_to, "wb") as f:
            f.write(raw)
    return raw


if __name__ == "__main__":
    print("cloud status :", bridge_status())
    print("pc status    :", pc_status())
    reply = ask_ai("You are being called from the user's own local agent. "
                   "Reply with exactly: local-api-ok")
    print("AI reply     :", reply)
