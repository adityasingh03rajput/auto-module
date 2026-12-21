# Screen Share AI Agent — Controller + PC Client

A two-part system that lets a Perchance AI page act as a **license server /
controller** for any number of PC clients. Each client logs in with a license
key and gets its own AI session — chat, screen sharing, voice, and agentic
desktop control of that PC.

## Architecture

```
Perchance controller page (index.html + main.pjs)
        │   issues licenses, routes requests, runs the AI (generateText)
        │   subscribes sca/v1/+/task  (all sessions, one wildcard topic)
        ▼
Public MQTT broker (broker.emqx.io)  — HMAC-signed, NOT encrypted
        ▲
        │   publishes sca/v1/<hash>/task, subscribes .../reply
PC client (server.py → sca_client package)
        │   /send web UI: license login, chat, screen share, talk
        │   desktop relay: screenagent/v1/<CODE>/up|down
        ▼
  Local desktop actions (screenshot, click, type, keys, scroll)
```

- **Controller** = `index.html` + `main.pjs`, published as a Perchance
  generator. It is the brain: license CRUD, per-session sub-agents (own
  transcript, persona, screen blob), a global AI queue so sessions never
  collide inside Perchance's shared `generateText` console, and an admin
  sign-in gate.
- **Client** = `server.py` (thin launcher) + `sca_client/` package. Runs on
  the user's PC, serves the `/send` web UI on `127.0.0.1:8765`, and relays
  everything over MQTT.

## Quickstart

### 1. Controller (Perchance)

1. Publish `index.html` + `main.pjs` as a generator on perchance.org.
2. Open the page, sign in (default `adion` / `adion` — change
   `CTL_ADMIN_ID` / `CTL_ADMIN_PASS` in `index.html` before publishing).
3. In the dashboard, create a license: client name, persona
   (Chloe / Guide / Debugger / Tutor / Narrator / QA), expiry.
4. Copy the key — format `XXXX-XXXX-XXXX`.

See `PERCHANCE-README.md` for details.

### 2. Client (PC)

```
py server.py
# open http://127.0.0.1:8765  (redirects to /send)
# paste the license key → Log in → chat / share screen / talk
```

Requirements: Python 3.9+, no third-party packages (stdlib only).

## Protocol

A license key **is** the session code. Both sides derive everything from it:

| Value | Derivation |
|---|---|
| Desktop token | `b64url(sha256("screenagent-session-token-v1:"+code))[:32]` |
| Cloud key | `sha256hex("screenagent-session-cloud-v1:"+code)` |
| Topic code | `sha256hex("screenagent-cloud-v1:"+cloudkey)[:32]` |

Topics:

- `sca/v1/<topiccode>/task` — client → controller: `login`, `logout`,
  `ping`, `llm-prompt`, `frame-chunk`/`frame-done`, `ui-result`
- `sca/v1/<topiccode>/reply` — controller → client: `login-ack`, `pong`,
  `llm-result`, `llm-chunk`, `ui`
- `screenagent/v1/<CODE>/up|down` — desktop action relay (token-authed)

Every `sca/v1` message is HMAC-SHA256 signed over `t|id|ts|nonce|data`
(±600 s window, nonce replay cache). Signing authenticates; it does **not**
encrypt — the broker is public, so don't send secrets over it.

## Repository layout

```
index.html, main.pjs   Perchance controller (license manager + dashboard + AI router)
server.py              thin launcher → sca_client
sca_client/            client package
  state.py             shared state (session, pairing, topics)
  crypto.py            license derivations + HMAC sign/verify
  mqtt.py              minimal MQTT 3.1.1 client (TLS, pub/sub)
  cloud.py             pairing, login/logout/ping, ask, frames, SDUI
  relay.py             desktop relay over screenagent/v1 topics
  desktop.py           local actions: screenshot/click/type/key/scroll/status
  web.py               HTTP server + /send page + JSON API
  main.py              startup, arg parsing, keepalive
  util.py              logging helpers
local_ai_api.py        helper API: ask_ai(), pc_screenshot(), pc_do()
bridge/                legacy single-file bridge (reference)
src/                   voice sample + original changelog README
PERCHANCE-README.md    controller-side guide
EXPORT-README.md       protocol/client reference
```

## Client JSON API (localhost:8765)

| Endpoint | Purpose |
|---|---|
| `GET /send` | Client web UI |
| `GET /console` | Page that embeds the controller + relays bridge calls |
| `GET /client-state` | Session status, pending UI prompts |
| `POST /login` | `{license}` — pair + sign in |
| `POST /logout`, `POST /ping` | Session control |
| `POST /cloud/ask` | `{instruction, mode, frameId, timeout}` → AI reply |
| `POST /frame` | Screen frame chunks `{fid, seq, data, done}` |
| `POST /ui-result` | Answer a controller UI prompt |
| `POST /desktop/*` | `/screenshot`, `/click`, `/move`, `/type`, `/key`, `/scroll`, `/status` (token required) |
| `GET /health` | Liveness probe |

## Security notes

- The MQTT broker is **public**: prompts, replies, and screenshots are
  signed but not encrypted. Use fresh licenses, keep keys private, revoke
  when done.
- Licenses live in the controller page's `localStorage` — clearing site
  data loses them. Copy keys you still need.
- The admin login on the controller is a **client-side gate**: it deters
  casual visitors, but credentials are visible in page source. Anyone with
  a license key can chat as that session and (with the client bridge
  running) control that PC's desktop.
- The controller must stay open; clients get timeouts while it's closed.

## License

See `src/README.md` for the original project changelog.
