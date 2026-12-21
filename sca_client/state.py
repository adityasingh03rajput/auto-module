"""Shared mutable state for the client. Modules mutate attributes here so
everyone sees the same live values (paired session, MQTT handles, pending
request maps)."""

VERSION = "2.0.0"


class BridgeError(Exception):
    pass

# Bridge HTTP auth token (derived from --code or random).
TOKEN = ""
GENERATOR_NAME = ""

# Cloud session (paired license).
CLOUD_KEY = ""            # pairing key derived from the license code
RELAY_DISPLAY = ""        # display form of the paired code
CLOUD_CODE = ""           # broker topic hash derived from CLOUD_KEY
CLOUD_MQ = None           # RelayMqtt for sca/v1/<hash>/{task,reply}
CLOUD_TASK_TOPIC = ""
CLOUD_REPLY_TOPIC = ""
CLOUD_PENDING = {}        # msg id -> {event,result,chunks}
CLOUD_PENDING_LOCK = None  # set in cloud.py (threading.Lock)
CLOUD_SEEN = {}           # replay cache nonce -> ts
FRAME_STORE = {}          # fid -> {chunks:{},done}
UI_QUEUE = []             # SDUI pushes for the /send page
RESULT_INBOX = []         # llm results with no live pending caller (delivered via /client-state poll)
ASK_JOBS = {}             # async ask job id -> {done,ok,text,error}
CANCELLED = set()         # job ids the user stopped (web /cancel)
JOB_MSG = {}              # web job id -> cloud msg id (for controller cancel)
CANCELLED_MSG = set()     # cloud msg ids cancelled (late results dropped)

# Pairing.
PAIRED_CODE = ""          # normalized license code this client paired with
PAIRED_BROKER = "emqx"    # server host:port this client paired with
CLOUD_DERIVED = False     # key was derived from the code (vs --cloud-key)
PAIR_BROKER = "emqx"
PAIR_LOCK = None          # set in cloud.py (threading.Lock)
_RELAY_PAIRED_FOR = [""]
CREATED_CODE = ""

# Session info returned by the controller at login.
SESSION = {"logged_in": False, "persona": "", "agent": "", "expires": None,
           "session": "", "label": ""}
LOGIN_EVENT = None        # threading.Event set when login-ack/pong arrives

QUIET_SETUP = False
SETUP_PRINTED = False

LAST_SIZE = {"w": None, "h": None}
