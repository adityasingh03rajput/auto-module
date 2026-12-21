"""Protocol v2 crypto: license-code derivations and HMAC message signing.

A license key IS the session code (XXXX-XXXX-XXXX). From it both sides
derive identically:
  token      = b64url(sha256("screenagent-session-token-v1:"+code))[:32]
  cloud key  = sha256hex("screenagent-session-cloud-v1:"+code)
  topic code = sha256hex("screenagent-cloud-v1:"+cloudkey)[:32]
Messages on sca/v1/<topiccode>/{task,reply} are HMAC-SHA256 signed over
t|id|ts|nonce|data with a +-600s timestamp and nonce replay cache.
Signing authenticates; it does NOT encrypt — the broker is public.
"""

import base64
import hashlib
import hmac
import secrets
import threading
import time

from . import state


def cloud_derive_code(key):
    return hashlib.sha256(("screenagent-cloud-v1:" + key).encode("utf-8")).hexdigest()[:32]


def derive_token(code_norm):
    raw = hashlib.sha256(("screenagent-session-token-v1:" + code_norm).encode("utf-8")).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii")[:32]


def derive_cloud_key(code_norm):
    return hashlib.sha256(("screenagent-session-cloud-v1:" + code_norm).encode("utf-8")).hexdigest()


def norm_code(s):
    return "".join(c for c in str(s or "").upper() if c.isalnum())


def ses_display(code):
    code = str(code or "").replace("-", "").upper()
    return (code[:4] + "-" + code[4:8] + "-" + code[8:12]) if len(code) == 12 else code


def cloud_make(t, data, extra=None, msg_id=None):
    ts = int(time.time())
    nonce = secrets.token_hex(16)
    msg_id = msg_id or ("c" + secrets.token_hex(8))
    sig = hmac.new(state.CLOUD_KEY.encode("utf-8"),
                   ("%s|%s|%s|%s|%s" % (t, msg_id, ts, nonce, data)).encode("utf-8"),
                   hashlib.sha256).hexdigest()
    msg = {"t": t, "id": msg_id, "ts": ts, "nonce": nonce, "data": data, "sig": sig}
    if extra:
        msg.update(extra)
    return msg


def cloud_verify(msg):
    try:
        if not state.CLOUD_KEY or not isinstance(msg, dict):
            return False
        if not msg.get("t") or not msg.get("id") or not msg.get("sig") or not msg.get("nonce"):
            return False
        now = int(time.time())
        if abs(now - int(msg.get("ts") or 0)) > 600:
            return False
        exp = hmac.new(state.CLOUD_KEY.encode("utf-8"),
                       ("%s|%s|%s|%s|%s" % (msg.get("t"), msg.get("id"), msg.get("ts"),
                                            msg.get("nonce"), msg.get("data") or "")).encode("utf-8"),
                       hashlib.sha256).hexdigest()
        if not hmac.compare_digest(exp, str(msg.get("sig"))):
            return False
        nonce = str(msg.get("nonce"))
        if nonce in state.CLOUD_SEEN:
            return False
        state.CLOUD_SEEN[nonce] = now
        for old in [n for n, t in state.CLOUD_SEEN.items() if now - t > 600]:
            state.CLOUD_SEEN.pop(old, None)
        return True
    except Exception:
        return False
