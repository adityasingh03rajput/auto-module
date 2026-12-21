"""Entry point: arg parsing + server/relay startup (same flags as v1.3.4)."""

import argparse
import builtins
import platform
import secrets
import shutil
import threading
import time

from . import state
from .state import BridgeError
from .util import log
from .crypto import derive_token, derive_cloud_key, norm_code, cloud_derive_code
from .cloud import BROKERS, load_cloud_key, run_cloud_relay, print_setup_code
from .relay import run_mqtt_relay
from .web import make_server


def main():
    ap = argparse.ArgumentParser(description="PC client for the Screen Share AI Agent controller")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1, localhost only)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default=None, help="bridge token (a random one is generated and printed if omitted)")
    ap.add_argument("--generator", default="82ilmqb0gk", help="generator name embedded by the /console page (perchance.org/NAME)")
    ap.add_argument("--mqtt", action="store_true", help="also serve desktop actions over the public MQTT relay")
    ap.add_argument("--broker", default="emqx", choices=sorted(BROKERS), help="MQTT relay broker (default emqx)")
    ap.add_argument("--code", default=None, help="license/session code to pair with (default: pair later via /send)")
    ap.add_argument("--cloud", action="store_true", help="enable the cloud session listener (init key from --cloud-key, SCREENAGENT_CLOUD_KEY env, or cloud-key.txt)")
    ap.add_argument("--cloud-key", default=None, help="cloud init key (prefer env var or cloud-key.txt; CLI args can leak)")
    ap.add_argument("--only-code", action="store_true", help="print ONLY the single setup code line (SAB1|CODE|TOKEN|KEY); needs --cloud --mqtt")
    args = ap.parse_args()

    state.QUIET_SETUP = bool(args.only_code)
    if state.QUIET_SETUP:
        if not (args.cloud and args.mqtt):
            ap.error("--only-code needs --cloud --mqtt (the single code carries CODE + TOKEN + cloud key)")
        builtins.print = lambda *a, **k: None

    _code_norm = norm_code(args.code)
    if not _code_norm:
        try:
            from . import persist as _persist
            _saved = _persist.load_pair()
            if _saved:
                _code_norm = _saved["code"]
                args.code = _code_norm
                print(" Restored saved license from screen-share-state.json (auto sign-in).", flush=True)
        except Exception:
            pass
    state.TOKEN = args.token or (derive_token(_code_norm) if _code_norm else secrets.token_urlsafe(24))
    state.GENERATOR_NAME = args.generator or ""
    state.PAIR_BROKER = args.broker or "emqx"

    _explicit_key = ""
    _explicit_src = ""
    try:
        _explicit_key, _explicit_src = load_cloud_key(args)
    except BridgeError:
        _explicit_key = ""
    if _code_norm and not _explicit_key:
        # One-code pairing: --code alone pairs chat + relay (key derived).
        state.PAIRED_CODE = _code_norm
        state.CLOUD_DERIVED = True
        state.CLOUD_KEY = derive_cloud_key(_code_norm)
        print(" Paired with license code: session key derived from it (value never printed).", flush=True)
    elif _explicit_key:
        state.CLOUD_KEY = _explicit_key
        print(" Cloud init key loaded from %s (value never printed)." % _explicit_src, flush=True)

    cloud_enabled = bool(args.cloud or state.CLOUD_DERIVED or _explicit_key)
    relay_enabled = bool(args.mqtt or _code_norm)
    if args.cloud and not cloud_enabled:
        ap.error("no usable cloud init key and no --code/license to derive one from: use --code <LICENSE from the controller>, or --cloud-key / SCREENAGENT_CLOUD_KEY / cloud-key.txt")

    server = make_server(args.host, args.port)
    print("=" * 64, flush=True)
    print(" PC client v%s running on %s (%s)" % (state.VERSION, platform.system(), platform.machine()), flush=True)
    print(" UI: open http://%s:%d/send — log in with your license key, then chat." % (args.host, args.port), flush=True)
    print(" URL:   http://%s:%d" % (args.host, args.port), flush=True)
    print(" If Connect fails in Chrome, open http://%s:%d/console instead -" % (args.host, args.port), flush=True)
    print(" it embeds the controller and relays bridge calls (Local Network Access fix).", flush=True)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(" WARNING: bound to a non-localhost address — anyone who can reach", flush=True)
        print(" this port AND knows the token can control this desktop. Don't.", flush=True)
    if platform.system() == "Darwin":
        print(" macOS note: System Events automation needs Accessibility permission", flush=True)
        print(" for your terminal/Python (System Settings > Privacy & Security).", flush=True)
    if platform.system() == "Linux" and not shutil.which("xdotool"):
        print(" Linux note: install xdotool for mouse/keyboard control.", flush=True)
    print(" Press Ctrl+C to stop.", flush=True)
    print("=" * 64, flush=True)

    def _mqtt_thread():
        try:
            run_mqtt_relay(args)
        except Exception as e:
            print("MQTT relay failed: %s" % e, flush=True)

    def _serve_forever():
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

    if relay_enabled and cloud_enabled:
        threading.Thread(target=_serve_forever, daemon=True).start()
        threading.Thread(target=_mqtt_thread, daemon=True).start()
        try:
            run_cloud_relay(args)
        except BridgeError as e:
            print("Cloud relay failed: %s" % e, flush=True)
            print("(Desktop MQTT relay + HTTP bridge still running on %d; press Ctrl+C to stop.)" % args.port, flush=True)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
            server.shutdown()
        except KeyboardInterrupt:
            print("\nClient stopped.", flush=True)
            server.shutdown()
        return
    if cloud_enabled:
        threading.Thread(target=_serve_forever, daemon=True).start()
        try:
            run_cloud_relay(args)
        except BridgeError as e:
            print("Cloud relay failed: %s" % e, flush=True)
            print("(HTTP bridge still running on %d; press Ctrl+C to stop.)" % args.port, flush=True)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
            server.shutdown()
        except KeyboardInterrupt:
            print("\nClient stopped.", flush=True)
            server.shutdown()
        return
    if relay_enabled:
        threading.Thread(target=_serve_forever, daemon=True).start()
        try:
            run_mqtt_relay(args)
        except BridgeError as e:
            print("MQTT relay failed: %s" % e, flush=True)
            print("(HTTP bridge still running on %d; press Ctrl+C to stop.)" % args.port, flush=True)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
            server.shutdown()
        except KeyboardInterrupt:
            print("\nClient stopped.", flush=True)
            server.shutdown()
        return
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nClient stopped.", flush=True)
        server.shutdown()
