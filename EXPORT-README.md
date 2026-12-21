# Screen Share AI Agent — Controller + Client (v2)

Split architecture: the Perchance page is now a **license server / controller**
with a full dashboard, and the local PC side is a **modular client** that logs
in with a license key. Many clients can be connected at once; each gets its
own sub-agent (own memory, persona, screen) on the controller.

## Parts

### 1. Controller — `index.html` + `main.pjs` (Perchance generator)
Open/save the generator so the public page runs it, then keep it open — it is
the brain (Perchance `generateText` plugin) and the license server.

- **Licenses box**: create keys (label, persona, expiry: never/1d/7d/30d/custom
  hours). A license key IS the client's session code (XXXX-XXXX-XXXX). Keys
  are stored in the page's localStorage; expired/revoked keys are refused at
  login and on every request.
- **Sessions table**: every license/client — online status, last seen,
  request/action/screen counts, license state. "View" opens the session log.
- **Session viewer**: full per-client log — every request, reply, screen
  frame, agentic desktop task (screenshot/click/type/scroll results), SDUI
  prompts and UI answers.
- **Call settings**: parallel AI calls (1–4) and session idle timeout. All
  session AI calls pass through ONE global queue because Perchance's
  generateText console is shared — sessions wait their turn instead of
  colliding (this fixes the old "host is busy / no response" confusion).
- **Controller MQTT**: subscribes `sca/v1/+/task` (all sessions) and
  `screenagent/v1/+/down` (all desktop relays), verifies each message with
  that session's derived key.

### 2. Client — `server.py` + `sca_client/` package
Run `py server.py` (or `python -m sca_client`) in your own terminal, open
`http://127.0.0.1:8765/send`, paste your **license key**, press Log in —
then chat, Talk, Share screen, or let the agent run desktop tasks.

Modules: `config/state` (shared state), `crypto` (code→key derivations +
HMAC sign/verify), `mqtt` (minimal MQTT client), `desktop` (screenshot /
click / move / type / key / scroll per-OS), `cloud` (pairing, login/logout/
ping keepalive, ask, frames, SDUI queue), `relay` (desktop relay topics),
`web` (HTTP server + /send + /console pages), `main` (args + startup).
`server.py` is a thin launcher; `local_ai_api.py` still works unchanged
(it only needs the bridge TOKEN for its HTTP calls).

## Protocol v2 (unchanged crypto, new session types)
- License code → token, cloud key, topic hash — identical derivation on both
  sides (see `sca_client/crypto.py` / `sesDerive*` in index.html).
- Chat channel: `sca/v1/<hash>/task|reply`, HMAC-signed (t|id|ts|nonce|data,
  ±600s, nonce replay cache).
- New message types: client→controller `login`, `logout`, `ping`;
  controller→client `login-ack` (persona/agent/expiry), `pong`.
  Existing `llm-prompt`, `llm-chunk`, `llm-result`, `frame-chunk/done`,
  `ui`, `ui-result`, `exec*` all still work, now per-session.
- Desktop relay: `screenagent/v1/<CODE>/up|down` per session code.
- Public broker (EMQX): signed, NOT encrypted. Fresh license per client;
  revoke/expire from the dashboard; stop clients when finished.

## Files
- `index.html` + `main.pjs` — controller page (save the generator).
- `server.py`, `sca_client/` — PC client package (thin launcher + modules).
- `local_ai_api.py` — ask_ai / pc_status / pc_do / pc_screenshot helpers.
- `bridge/` — previous single-file bridge (v1.3.4) kept for reference.
- `src/` — README + voice sample used by the host page.
