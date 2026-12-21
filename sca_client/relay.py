"""MQTT desktop relay: screenagent/v1/<CODE>/up|down.

The controller page publishes desktop calls on /up; this client executes
them locally via dispatch_call and returns results (screenshots chunked)
on /down. Token-authenticated with the code-derived token.
"""

import json
import platform
import secrets
import threading

from . import state
from .state import BridgeError, VERSION
from .util import log
from .crypto import derive_token
from .mqtt import RelayMqtt
from .desktop import dispatch_call, do_status
from .cloud import BROKERS, parse_server_url


def run_mqtt_relay(args):
    state.RELAY_DISPLAY = ""
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    code = "".join(c for c in str(getattr(args, "code", "") or "").upper() if c.isalnum())
    if not code:
        code = "".join(secrets.choice(alphabet) for _ in range(12))
    if len(code) < 8:
        raise BridgeError("relay code too short (need at least 8 characters)")
    display = ("%s-%s-%s" % (code[0:4], code[4:8], code[8:12])) if len(code) == 12 else code
    state.RELAY_DISPLAY = display
    host, port = parse_server_url(getattr(args, "server", None) or getattr(args, "broker", "emqx"))
    base = "screenagent/v1/%s" % code
    up_topic, down_topic = base + "/up", base + "/down"
    holder = {}

    def send(obj):
        holder["mq"].publish(down_topic, json.dumps(obj))

    def handle(_topic, payload):
        try:
            msg = json.loads(payload.decode("utf-8"))
        except Exception:
            return
        t = msg.get("t")
        if t == "hello":
            if msg.get("token") != state.TOKEN:
                log("relay <- hello (BAD token)")
                send({"t": "err", "msg": "bad token"})
                return
            log("relay <- hello (token ok) -> ready")
            try:
                st = do_status()
                scr, plat = st.get("screen"), st.get("platform")
            except Exception:
                scr, plat = None, platform.system()
            send({"t": "ready", "service": "desktop-bridge", "version": VERSION,
                  "platform": plat, "screen": scr})
            return
        if t != "call":
            return
        cid, path, body = msg.get("id"), msg.get("path", "/status"), msg.get("body") or {}
        log("relay <- call %s (token %s)" % (path, "ok" if msg.get("token") == state.TOKEN else "BAD"))

        def work():
            if msg.get("token") != state.TOKEN:
                send({"t": "result", "id": cid, "ok": False, "error": "bad token"})
                return
            try:
                result = dispatch_call(path, body)
            except BridgeError as e:
                send({"t": "result", "id": cid, "ok": False, "error": str(e)})
                return
            except Exception as e:
                log("relay call %s unexpected error %r" % (path, e))
                send({"t": "result", "id": cid, "ok": False, "error": "unexpected: %s" % e})
                return
            if isinstance(result, dict) and result.get("image"):
                b64 = result["image"].split(",", 1)[-1]
                chunks = [b64[i:i + 180000] for i in range(0, len(b64), 180000)] or [""]
                meta = {k: v for k, v in result.items() if k != "image"}
                _img0 = result.get("image") or ""
                meta["mime"] = _img0.split(";", 1)[0].replace("data:", "") if _img0.startswith("data:") else "image/png"
                meta["chunks"] = len(chunks)
                for seq, ch in enumerate(chunks):
                    send({"t": "shot", "id": cid, "seq": seq, "d": ch})
                send({"t": "result", "id": cid, "ok": True, "data": meta})
            else:
                send({"t": "result", "id": cid, "ok": True, "data": result})
            log("relay call %s ok" % path)

        threading.Thread(target=work, daemon=True).start()

    mq = RelayMqtt(host, port, "screenagent-pc-" + secrets.token_hex(4), handle)
    holder["mq"] = mq
    mq.subscribe(up_topic)
    print("=" * 64, flush=True)
    print(" MQTT relay on (broker %s:%d; session code from --code)." % (host, port), flush=True)
    print(" Codes are managed in the controller dashboard (licenses).", flush=True)
    print(" PUBLIC relay — broker sees plaintext; stop this client when finished.", flush=True)
    print("=" * 64, flush=True)
    try:
        while not mq._stop.is_set():
            mq._stop.wait(1)
    except KeyboardInterrupt:
        pass
    finally:
        mq.close()
