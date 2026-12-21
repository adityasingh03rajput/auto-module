"""Cloud session: pairing with a license, login/logout/ping, ask, frames.

Protocol v2 (signed, NOT encrypted — public broker sees plaintext):
  sca/v1/<topiccode>/task   client -> controller (login, logout, ping,
                            llm-prompt, frame-chunk/done, ui-result)
  sca/v1/<topiccode>/reply  controller -> client (login-ack, pong,
                            llm-chunk, llm-result, ui, exec, exec-shot)
Every message is HMAC-SHA256 signed (see crypto.py).
"""

import json
import os
import re
import secrets
import threading
import time

from . import state
from .state import BridgeError, VERSION
from .util import log
from .crypto import (cloud_derive_code, cloud_make, cloud_verify,
                     derive_cloud_key, derive_token, norm_code, ses_display)
from .mqtt import RelayMqtt
from . import persist
from .desktop import dispatch_call

BROKERS = {
    "emqx": ("broker.emqx.io", 8883),
    "mosquitto": ("test.mosquitto.org", 8883),
    "hive": ("broker.hivemq.com", 8883),
}

state.CLOUD_PENDING_LOCK = threading.Lock()
state.PAIR_LOCK = threading.Lock()


def parse_server_url(raw):
    """Parse a server URL (mqtts://broker.emqx.io:8883), host:port, or a
    broker name from BROKERS into (host, port). Empty means the default."""
    s = str(raw or "").strip()
    if not s:
        return BROKERS[state.PAIR_BROKER or "emqx"]
    low = s.lower()
    if low in BROKERS:
        return BROKERS[low]
    if "://" in s:
        scheme, rest = s.split("://", 1)
        scheme = scheme.lower()
        if scheme not in ("mqtts", "ssl", "tls"):
            raise BridgeError("unsupported server URL scheme '%s://' — use mqtts://host:8883" % scheme)
    else:
        rest = s
    rest = rest.split("/", 1)[0]
    host, _, port_s = rest.partition(":")
    host = host.strip()
    if not host or len(host) > 253 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for c in host):
        raise BridgeError("bad server URL host — use mqtts://broker.emqx.io:8883")
    try:
        port = int(port_s) if port_s else 8883
    except Exception:
        raise BridgeError("bad server URL port — use mqtts://broker.emqx.io:8883")
    if not (0 < port < 65536):
        raise BridgeError("bad server URL port — use mqtts://broker.emqx.io:8883")
    return host, port


def pair_with_code(code_norm, broker=None):
    """Pair this running bridge with a license code: derive token + cloud
    key, connect the cloud listener (and desktop relay) for that code.
    broker may be a server URL (mqtts://host:port), host:port, or a broker name."""
    if len(code_norm) < 8:
        raise BridgeError("license too short — paste the full key from the controller dashboard (XXXX-XXXX-XXXX)")
    if len(code_norm) > 32:
        raise BridgeError("license too long — paste exactly the key from the controller")
    host, port = parse_server_url(broker)
    chosen = "%s:%d" % (host, port)
    with state.PAIR_LOCK:
        _prev_code = state.PAIRED_CODE
        _prev_broker = state.PAIRED_BROKER
        if _prev_code == code_norm and _prev_broker == chosen and state.CLOUD_MQ:
            return {"ok": True, "already": True}
        state.PAIRED_CODE = code_norm
        state.PAIRED_BROKER = chosen
        state.CLOUD_DERIVED = True
        state.TOKEN = derive_token(code_norm)
        state.CLOUD_KEY = derive_cloud_key(code_norm)
        state.CLOUD_CODE = cloud_derive_code(state.CLOUD_KEY)
        base = "sca/v1/%s" % state.CLOUD_CODE
        state.CLOUD_TASK_TOPIC, state.CLOUD_REPLY_TOPIC = base + "/task", base + "/reply"
        try:
            persist.save_pair(code_norm, chosen)
        except Exception:
            pass
        if state.CLOUD_MQ and (_prev_code != code_norm or _prev_broker != chosen):
            try:
                state.CLOUD_MQ.close()
            except Exception:
                pass
            state.CLOUD_MQ = None
        if not state.CLOUD_MQ:
            mq = RelayMqtt(host, port, "screenagent-cloud-pc-" + secrets.token_hex(4), cloud_handle)
            state.CLOUD_MQ = mq
            mq.subscribe(state.CLOUD_REPLY_TOPIC)
            log("cloud paired with license — listening for the controller's replies")
        if state._RELAY_PAIRED_FOR[0] != code_norm + "|" + chosen:
            state._RELAY_PAIRED_FOR[0] = code_norm + "|" + chosen
            fake = type("A", (), {"code": code_norm, "server": chosen})()
            threading.Thread(target=lambda: _relay_quiet(fake), daemon=True).start()
        return {"ok": True, "already": False}


def _relay_quiet(fake_args):
    try:
        from .relay import run_mqtt_relay
        run_mqtt_relay(fake_args)
    except Exception as e:
        log("paired desktop relay failed: %s" % e)


def create_new_code():
    """Create a fresh code on this client (same format/alphabet as the
    controller) and pair with it — used when the controller is not in
    license mode. The /send page shows it for pasting into the controller."""
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    code_norm = "".join(secrets.choice(alphabet) for _ in range(12))
    disp = ses_display(code_norm)
    pair_with_code(code_norm)
    state.CREATED_CODE = disp
    return disp


def print_setup_code():
    if state.RELAY_DISPLAY and state.TOKEN and state.CLOUD_KEY and not state.SETUP_PRINTED:
        state.SETUP_PRINTED = True
        line = "SAB1|%s|%s|%s" % (state.RELAY_DISPLAY, state.TOKEN, state.CLOUD_KEY)
        if state.QUIET_SETUP:
            import sys
            sys.__stdout__.write(line + "\n")
            sys.__stdout__.flush()


def cloud_publish(topic, msg):
    if not state.CLOUD_MQ:
        raise BridgeError("cloud session is not connected (pair with a license first)")
    state.CLOUD_MQ.publish(topic, json.dumps(msg))


def session_login(label="", version=""):
    """Send a signed login to the controller and wait for login-ack.
    Returns the session info dict (persona, expires, agent) or raises."""
    if not state.CLOUD_MQ:
        raise BridgeError("cloud session is not connected")
    if state.LOGIN_EVENT is None:
        state.LOGIN_EVENT = threading.Event()
    state.LOGIN_EVENT.clear()
    state.SESSION.update({"logged_in": False})
    msg = cloud_make("login", json.dumps({"label": label or "", "version": version or VERSION}),
                     {}, "login-" + secrets.token_hex(6))
    cloud_publish(state.CLOUD_TASK_TOPIC, msg)
    log("cloud -> login (%s)" % ses_display(state.PAIRED_CODE))
    got = state.LOGIN_EVENT.wait(15)
    if not got or not state.SESSION.get("ok"):
        raise BridgeError("controller did not accept the login — is the license active "
                          "and is the controller page open? (%s)" % (state.SESSION.get("error") or "timeout"))
    try:
        persist.save_pair(state.PAIRED_CODE, state.PAIRED_BROKER)
    except Exception:
        pass
    try:
        from .desktop import warm_desktop
        threading.Thread(target=warm_desktop, daemon=True).start()
    except Exception:
        pass
    return dict(state.SESSION)


def session_logout(clear_saved=True):
    if not state.CLOUD_MQ:
        return
    try:
        cloud_publish(state.CLOUD_TASK_TOPIC,
                      cloud_make("logout", "", {}, "logout-" + secrets.token_hex(6)))
    except Exception:
        pass
    state.SESSION["logged_in"] = False
    if clear_saved:
        try:
            persist.clear_pair()
        except Exception:
            pass


def session_ping():
    if not state.CLOUD_MQ:
        return
    try:
        cloud_publish(state.CLOUD_TASK_TOPIC,
                      cloud_make("ping", str(int(time.time())), {}, "ping-" + secrets.token_hex(6)))
    except Exception:
        pass


def _keepalive_loop():
    while True:
        time.sleep(60)
        try:
            session_ping()
        except Exception:
            pass


_KEEPALIVE_STARTED = [False]


def start_keepalive():
    if not _KEEPALIVE_STARTED[0]:
        _KEEPALIVE_STARTED[0] = True
        threading.Thread(target=_keepalive_loop, daemon=True).start()


# ---------------------------------------------------------------------------
# Fast lane: deterministic simple commands executed locally (no AI round-
# trip). Only fires when EVERY segment of the instruction matches a known
# pattern (open/type/press/click/scroll/wait/screenshot/move), so anything
# ambiguous falls through to the controller agent unchanged.
_FL_KEYNAMES = {"enter": "Enter", "tab": "Tab", "esc": "Escape", "escape": "Escape",
                "space": "Space", "spacebar": "Space", "backspace": "Backspace",
                "delete": "Delete", "del": "Delete", "home": "Home", "end": "End",
                "pageup": "PageUp", "pagedown": "PageDown", "up": "Up", "down": "Down",
                "left": "Left", "right": "Right"}
_FL_BANNED = ("password", "passphrase", "secret", "otp", "one-time code",
              "verification code", "credit card", "cvv")


def _fl_key_combo(raw):
    parts = [p.strip().lower() for p in str(raw).split("+") if p.strip()]
    if not parts or len(parts) > 4:
        return None
    out = []
    for p in parts:
        p = {"control": "ctrl", "ctrl": "ctrl", "alt": "alt", "shift": "shift",
             "win": "win", "windows": "win", "cmd": "win", "command": "win"}.get(p, p)
        if p in ("ctrl", "alt", "shift", "win"):
            out.append(p)
        elif len(parts) == 1 and p in _FL_KEYNAMES:
            out.append(_FL_KEYNAMES[p])
        elif re.fullmatch(r"f\d{1,2}|[a-z0-9]", p):
            out.append(p.upper() if len(parts) == 1 and p.startswith("f") and p[1:].isdigit() else p)
        else:
            return None
    return "+".join(out)


def _fl_segment(seg):
    """One instruction segment -> (path, body, label) or None."""
    s = seg.strip().strip(".").strip()
    if not s:
        return None
    low = s.lower()
    m = re.match(r"^(?:take|get|capture)(?:\s+a)?\s+screenshot$", low)
    if m:
        return ("/screenshot", {"jpeg": True, "maxWidth": 1280, "quality": 72}, "screenshot")
    m = re.match(r"^(?:open|launch|start|go\s+to|visit|browse\s+to)\s+(.+)$", s, re.I)
    if m:
        target = m.group(1).strip().strip("\"'")
        if not target or len(target) > 200:
            return None
        if re.match(r"^https?://", target, re.I):
            return ("/open", {"url": target}, "open " + target)
        if re.fullmatch(r"[\w-]+(\.[\w-]+)+(/[^\s]*)?", target) and " " not in target:
            return ("/open", {"url": "https://" + target}, "open " + target)
        if " " in target:
            return None
        return ("/open", {"app": target}, "open " + target)
    m = re.match(r"^(?:type|write)\s+(.+)$", s, re.I | re.S)
    if m:
        text = m.group(1).strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            text = text[1:-1]
        if not text or len(text) > 2000:
            return None
        return ("/type", {"text": text}, "type '" + text[:40] + "'")
    m = re.match(r"^(?:press|hit|push)\s+(.+)$", s, re.I)
    if m:
        combo = _fl_key_combo(m.group(1))
        return ("/key", {"key": combo}, "press " + combo) if combo else None
    m = re.match(r"^(?:click|tap)(?:\s+at)?\s+(\d+)\s*,\s*(\d+)$", low)
    if m:
        x, y = int(m.group(1)), int(m.group(2))
        return ("/click", {"x": x, "y": y, "relative": x <= 1000 and y <= 1000},
                "click %d,%d" % (x, y))
    m = re.match(r"^move(?:\s+the\s+mouse)?(?:\s+to)?\s+(\d+)\s*,\s*(\d+)$", low)
    if m:
        x, y = int(m.group(1)), int(m.group(2))
        return ("/move", {"x": x, "y": y, "relative": x <= 1000 and y <= 1000},
                "move to %d,%d" % (x, y))
    m = re.match(r"^scroll\s+(up|down)(?:\s+(\d+))?$", low)
    if m:
        amt = int(m.group(2) or 600)
        return ("/scroll", {"direction": m.group(1), "amount": amt},
                "scroll %s %d" % (m.group(1), amt))
    m = re.match(r"^wait\s+(\d+(?:\.\d+)?)\s*(ms|millisecond|milliseconds|s|sec|secs|second|seconds)?$", low)
    if m:
        v = float(m.group(1))
        ms = int(v if m.group(2) == "ms" or (m.group(2) and m.group(2).startswith("milli")) else v * 1000)
        if ms < 0 or ms > 30000:
            return None
        return ("/wait", {"ms": ms}, "wait %dms" % ms)
    return None


def _fastlane_try(instruction):
    """Execute a fully-deterministic instruction locally. Returns a result
    dict, or None to fall through to the controller. If some steps already
    ran and a later one fails, returns ok=False (never silently re-runs)."""
    text = str(instruction or "").strip()
    if not text or len(text) > 2000:
        return None
    low = text.lower()
    if any(w in low for w in _FL_BANNED):
        return None
    parts = [p for p in re.split(r"\s*;\s*|\s*,\s*then\s+|\s+and\s+then\s+|\s+then\s+",
                                 text, flags=re.I) if p.strip()]
    if not parts or len(parts) > 6:
        return None
    steps = []
    for p in parts:
        st = _fl_segment(p)
        if st is None:
            return None
        steps.append(st)
    labels = []
    for i, (path, body, label) in enumerate(steps):
        try:
            r = dispatch_call(path, body)
        except Exception as e:
            if labels:
                return {"ok": False, "text": "", "error":
                        "fast lane stopped at '%s': %s (already done: %s)"
                        % (label, e, "; ".join(labels)), "fastlane": True}
            log("fast lane declined (%s): %s" % (label, e))
            return None
        if isinstance(r, dict) and r.get("width"):
            label = "screenshot (%sx%s)" % (r.get("width"), r.get("height"))
        labels.append(label)
        if i < len(steps) - 1:
            time.sleep(0.15)
    log("fast lane executed: %s" % "; ".join(labels))
    return {"ok": True, "text": "Done (fast lane, no AI): " + "; ".join(labels) + ".",
            "fastlane": True}


def cloud_ask(instruction, start_with="", stop_sequences=None, mode="ticket", timeout=300, frame_id="", on_chunk=None, cancel_id=""):
    """Ask the controller (Perchance backend via the page) and wait.
    on_chunk(text) fires from the MQTT reader thread for each streamed chunk.
    cancel_id (web job id) lets POST /cancel stop this wait + tell the
    controller to abandon the task."""
    if not state.CLOUD_MQ:
        raise BridgeError("cloud session is not connected (pair with a license first)")
    if (mode or "ticket") == "agent" and not frame_id and not start_with:
        try:
            fl = _fastlane_try(instruction)
        except Exception as e:
            log("fast lane error: %s" % e)
            fl = None
        if fl is not None:
            return fl
    msg_id = "c" + secrets.token_hex(8)
    entry = {"event": threading.Event(), "result": None, "chunks": [], "on_chunk": on_chunk}
    with state.CLOUD_PENDING_LOCK:
        state.CLOUD_PENDING[msg_id] = entry
    if cancel_id:
        state.JOB_MSG[cancel_id] = msg_id
    try:
        msg = cloud_make("llm-prompt", instruction, {
            "instruction": instruction, "startWith": start_with or "",
            "stopSequences": stop_sequences or [], "mode": mode or "ticket", "frameId": frame_id or "",
        }, msg_id)
        cloud_publish(state.CLOUD_TASK_TOPIC, msg)
        log("cloud -> prompt %s (%s, %d chars)" % (msg_id, mode or "ticket", len(instruction)))
        deadline = time.time() + timeout
        while True:
            if cancel_id and cancel_id in state.CANCELLED:
                state.CANCELLED_MSG.add(msg_id)
                try:
                    cloud_publish(state.CLOUD_TASK_TOPIC,
                                  cloud_make("cancel", msg_id, {}, "cancel-" + secrets.token_hex(6)))
                except Exception:
                    pass
                raise BridgeError("cancelled by user")
            remaining = deadline - time.time()
            if remaining <= 0:
                raise BridgeError("controller reply timed out after %ds (is the controller page open "
                                  "and is this license still active?)" % timeout)
            if entry["event"].wait(min(0.5, remaining)):
                break
        res = entry["result"] or {}
        text = res.get("text")
        if (text is None or text == "") and entry["chunks"]:
            text = "".join(entry["chunks"])
        return {"ok": bool(res.get("ok")), "text": text if text is not None else "",
                "stopReason": res.get("stopReason"), "error": res.get("error"),
                "actions": res.get("actions") or []}
    finally:
        with state.CLOUD_PENDING_LOCK:
            state.CLOUD_PENDING.pop(msg_id, None)
        if cancel_id:
            state.JOB_MSG.pop(cancel_id, None)


def cloud_cancel_job(job_id):
    """Stop a web ask job: locally (wait loop sees CANCELLED) and on the
    controller (cancel message naming the cloud msg id, so its agent loop
    abandons the task between rounds). Returns True if a live job matched."""
    job_id = str(job_id or "")
    if not job_id:
        return False
    state.CANCELLED.add(job_id)
    msg_id = state.JOB_MSG.get(job_id) or ""
    if msg_id:
        state.CANCELLED_MSG.add(msg_id)
    if state.CLOUD_MQ and msg_id:
        try:
            cloud_publish(state.CLOUD_TASK_TOPIC,
                          cloud_make("cancel", msg_id, {}, "cancel-" + secrets.token_hex(6)))
            log("cloud -> cancel %s (job %s)" % (msg_id, job_id))
        except Exception as e:
            log("cloud cancel publish failed: %s" % e)
    return bool(msg_id)


def publish_frame(fid):
    """Publish a client-captured screen frame (chunked b64) to the controller,
    followed by frame-done; the following llm-prompt references it."""
    entry = state.FRAME_STORE.pop(fid, None)
    if not entry:
        raise BridgeError("frame not found or already sent")
    chunks = entry.get("chunks") or {}
    for seq in sorted(chunks):
        cloud_publish(state.CLOUD_TASK_TOPIC,
                      cloud_make("frame-chunk", chunks[seq], {"fid": fid, "seq": seq}))
    cloud_publish(state.CLOUD_TASK_TOPIC,
                  cloud_make("frame-done", "", {"fid": fid, "count": len(chunks)}))
    return len(chunks)


def drain_ui():
    out = state.UI_QUEUE
    state.UI_QUEUE = []
    return out


def drain_results():
    out = state.RESULT_INBOX
    state.RESULT_INBOX = []
    return out


def _handle_login_ack(msg):
    try:
        info = json.loads(msg.get("data") or "{}")
    except Exception:
        info = {}
    state.SESSION.update({
        "ok": bool(msg.get("ok")),
        "logged_in": bool(msg.get("ok")),
        "persona": info.get("persona") or "",
        "agent": info.get("agent") or ("Chloe" if info.get("persona") == "chloe" else "Agent"),
        "expires": info.get("expires"),
        "session": info.get("session") or ses_display(state.PAIRED_CODE),
        "label": info.get("label") or "",
        "error": info.get("error") or ("" if msg.get("ok") else str(msg.get("error") or "login refused")),
    })
    if state.LOGIN_EVENT is not None:
        state.LOGIN_EVENT.set()
    log("cloud <- login-ack ok=%s persona=%s" % (state.SESSION.get("ok"), state.SESSION.get("persona")))


def cloud_handle(topic, payload):
    try:
        msg = json.loads(payload.decode("utf-8"))
    except Exception:
        return
    if not cloud_verify(msg):
        log("cloud <- rejected unsigned/stale/replayed message on %s" % topic)
        return
    t = msg.get("t")
    mid = msg.get("id")
    if t == "login-ack":
        _handle_login_ack(msg)
        return
    if t == "logout-ack":
        state.SESSION["logged_in"] = False
        return
    if t == "pong":
        state.SESSION["last_pong"] = int(time.time())
        return
    if topic == state.CLOUD_REPLY_TOPIC and t == "llm-chunk":
        with state.CLOUD_PENDING_LOCK:
            entry = state.CLOUD_PENDING.get(mid)
        if entry is not None:
            _chunk_text = str(msg.get("text") if msg.get("text") is not None else msg.get("data") or "")
            entry["chunks"].append(_chunk_text)
            _cb = entry.get("on_chunk")
            if _cb:
                try:
                    _cb(_chunk_text)
                except Exception:
                    pass
        return
    if topic == state.CLOUD_REPLY_TOPIC and t == "llm-result":
        with state.CLOUD_PENDING_LOCK:
            entry = state.CLOUD_PENDING.get(mid)
        log("cloud <- result %s ok=%s" % (mid, msg.get("ok")))
        if entry is not None:
            entry["result"] = msg
            entry["event"].set()
        else:
            _txt = msg.get("text") if msg.get("text") is not None else (msg.get("data") or "")
            if mid in state.CANCELLED_MSG:
                log("cloud <- dropped late result for cancelled %s" % mid)
            elif not any(_r.get("id") == mid for _r in state.RESULT_INBOX):
                state.RESULT_INBOX.append({"id": mid, "ok": bool(msg.get("ok")),
                                           "text": str(_txt or ""), "error": str(msg.get("error") or ""),
                                           "ts": int(time.time())})
                del state.RESULT_INBOX[:-20]
        try:
            cloud_publish(state.CLOUD_TASK_TOPIC, cloud_make("llm-ack", str(mid or "")))
        except Exception:
            pass
        return
    if topic == state.CLOUD_REPLY_TOPIC and t == "exec":
        path = str(msg.get("path") or "")
        body = {}
        try:
            body = json.loads(msg.get("bodyJson") or "{}")
        except Exception:
            body = {}

        def work():
            try:
                result = dispatch_call(path, body)
                log("cloud <- exec %s ok" % path)
                if isinstance(result, dict) and result.get("image"):
                    b64 = result["image"].split(",", 1)[-1]
                    chunks = [b64[i:i + 180000] for i in range(0, len(b64), 180000)] or [""]
                    for seq, ch in enumerate(chunks):
                        cloud_publish(state.CLOUD_TASK_TOPIC,
                                      cloud_make("exec-shot", ch, {"seq": seq}, mid))
                    meta = {k: v for k, v in result.items() if k != "image"}
                    meta["chunks"] = len(chunks)
                    data_text = json.dumps(meta)
                    cloud_publish(state.CLOUD_TASK_TOPIC,
                                  cloud_make("exec-result", data_text, {"ok": True, "result": {"data": meta}}, mid))
                else:
                    data_text = json.dumps(result)
                    cloud_publish(state.CLOUD_TASK_TOPIC,
                                  cloud_make("exec-result", data_text, {"ok": True, "result": {"data": result}}, mid))
            except Exception as e:
                log("cloud <- exec %s error %s" % (path, e))
                cloud_publish(state.CLOUD_TASK_TOPIC,
                              cloud_make("exec-result", str(e), {"ok": False, "error": str(e)}, mid))

        threading.Thread(target=work, daemon=True).start()
        return
    if topic == state.CLOUD_REPLY_TOPIC and t == "ui":
        ui = msg.get("ui") or {}
        try:
            state.UI_QUEUE.append(ui)
        except Exception:
            pass
        if len(state.UI_QUEUE) > 5:
            del state.UI_QUEUE[:-5]
        log("cloud <- ui push for client page: %s" % (ui.get("type") or "?"))
        return
    log("cloud <- ignored %s on %s" % (t, topic))


def load_cloud_key(args):
    key = (getattr(args, "cloud_key", "") or "").strip()
    source = "--cloud-key"
    if not key:
        key = (os.environ.get("SCREENAGENT_CLOUD_KEY") or "").strip()
        source = "SCREENAGENT_CLOUD_KEY env"
    if not key:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cloud-key.txt")
        try:
            with open(path, "r", encoding="utf-8") as f:
                parts = f.read().strip().split()
            key = parts[0] if parts else ""
            source = "cloud-key.txt"
        except Exception:
            key = ""
    if len(key) < 20:
        raise BridgeError("no usable cloud init key: get the initialization key from the controller's "
                          "Cloud Host Agent panel (editor, Get init key), then supply it via --cloud-key, "
                          "the SCREENAGENT_CLOUD_KEY environment variable, or a cloud-key.txt file beside the client")
    return key, source


def run_cloud_relay(args):
    if state.CLOUD_KEY:
        source = "license code (derived)" if state.CLOUD_DERIVED else "preset key"
    else:
        state.CLOUD_KEY, source = load_cloud_key(args)
    state.CLOUD_CODE = cloud_derive_code(state.CLOUD_KEY)
    host, port = BROKERS[getattr(args, "broker", "emqx")]
    base = "sca/v1/%s" % state.CLOUD_CODE
    state.CLOUD_TASK_TOPIC, state.CLOUD_REPLY_TOPIC = base + "/task", base + "/reply"
    mq = RelayMqtt(host, port, "screenagent-cloud-pc-" + secrets.token_hex(4), cloud_handle)
    state.CLOUD_MQ = mq
    mq.subscribe(state.CLOUD_REPLY_TOPIC)
    print("=" * 64, flush=True)
    print(" CLOUD SESSION (local side) ON: broker %s:%d" % (host, port), flush=True)
    print(" Init key loaded from %s (never printed)." % (source,), flush=True)
    print(" Pair with a license at http://127.0.0.1:8765/send — or POST /cloud/ask here.", flush=True)
    print(" PUBLIC broker sees plaintext prompts/replies (signed, not encrypted).", flush=True)
    print_setup_code()
    print("=" * 64, flush=True)
    # If a license was already paired via --code, log in to the controller now.
    if state.PAIRED_CODE:
        def _auto_login():
            for _try in range(120):
                try:
                    session_login(label="cli", version=VERSION)
                    start_keepalive()
                    log("controller login ok (auto)")
                    return
                except Exception as e:
                    log("controller login retry %d: %s" % (_try + 1, e))
                    time.sleep(15)
        threading.Thread(target=_auto_login, daemon=True).start()
    try:
        # Wait on the CURRENT cloud connection. pair_with_code() may replace
        # state.CLOUD_MQ at runtime (re-login with a new license closes the old
        # one); follow the replacement instead of exiting the client.
        cur = mq
        while True:
            if cur is None:
                time.sleep(1)
                cur = state.CLOUD_MQ
                continue
            cur._stop.wait(1)
            if state.CLOUD_MQ is not cur:
                cur = state.CLOUD_MQ
                continue
            if cur._stop.is_set():
                break
    except KeyboardInterrupt:
        pass
    finally:
        session_logout(clear_saved=False)
        state.CLOUD_MQ = None
        mq.close()
