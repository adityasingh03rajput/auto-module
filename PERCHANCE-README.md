# Perchance Controller — setup & usage

This folder's `index.html` + `main.pjs` are a **Perchance generator**. When
saved/published, the public page becomes the **license server and brain** for
your PC clients. Keep it open in a browser tab while clients are connected —
it answers every request through Perchance's `generateText` plugin.

## 1. Publish the generator

1. Go to perchance.org → create/open a generator.
2. Paste the contents of `main.pjs` into the generator's code (it declares the
   title, tags, and the two plugins the page needs: `generateText` +
   `createServerSocket`).
3. Paste the contents of `index.html` into the page's HTML/code area —
   whatever the generator's "page code" input accepts (same as before).
4. Save/publish. Open the public page (`perchance.org/<name>`) in a normal
   browser tab — that tab is your controller.

> The page needs the AI plugin loaded, so give it a second after opening.
> Everything else (MQTT, licenses, sessions) works in any modern browser.

## 2. Create a license for a client

On the controller page, find **"Controller — licenses & sessions"**:

1. **Client name** — e.g. `Aditya's PC`.
2. **Persona** — which agent style that client gets (Chloe, Guide, Debugger,
   Tutor, Narrator, QA Tester).
3. **Expiry** — never / 1 day / 7 days / 30 days / custom hours.
4. Press **Create license** → copy the key (format `XXXX-XXXX-XXXX`).

Send that key to the client owner through any private channel. Anyone holding
the key can use that session until it expires or is revoked — treat it like a
password.

## 3. Admin sign-in

The page opens on a **sign-in screen** covering the whole UI (dashboard,
chat, everything). Default credentials:

- **Admin ID:** `adion`
- **Password:** `adion`

Change them in `index.html` before publishing — search for
`CTL_ADMIN_ID` / `CTL_ADMIN_PASS` in the controller script and set your own.
Sign-in persists in the browser until you press **Sign out** in the
dashboard header or clear site data.

> Note: this is a client-side gate on a public page. It keeps casual
> visitors out of the dashboard, but the credentials are visible in the
> page source — anyone determined can bypass it. Keep license management
> manual and revoke keys you don't trust.

## 4. What the dashboard shows

- **Stats row** — license count, sessions online, AI calls running right now,
  requests waiting in the queue.
- **Licenses** — every key with label, persona, expiry, status
  (active / expired / revoked). Buttons: Copy key, Revoke/Un-revoke, Delete.
- **Call settings** — max parallel AI calls (1–4) and session idle timeout.
  All client requests pass through one queue because Perchance's AI console
  is shared; raising the limit only helps if the backend tolerates it.
- **Sessions** — one row per client: online dot, last seen, counts of
  requests / agentic actions / screen frames, license state.
- **Session viewer** — press **View** on a session to see its full log:
  every message it sent, every reply, screen frames, desktop actions
  (screenshot/click/type results), and UI prompts it answered.

## 5. Client side (for reference)

On the client's PC:

```
py server.py
# open http://127.0.0.1:8765/send
# paste the license key -> Log in -> chat / share screen / talk
```

The client package lives in `sca_client/` (`server.py` is a thin launcher).
See `EXPORT-README.md` for protocol details.

## 6. Security notes

- The MQTT broker (broker.emqx.io) is **public**: prompts, replies, and
  screenshots travel signed but **not encrypted**. Use fresh licenses, keep
  keys private, revoke when done.
- Licenses are stored in **this page's localStorage** — clearing site data
  or using a different browser/device loses them. Export keys you still need
  (Copy key) before that happens.
- The controller must stay open; if the tab closes, clients get timeouts.
  Their messages are signed and will simply go unanswered until it reopens.
- Anyone with a license key can chat as that session and (if the client
  bridge is running) ask the agent to control that PC's desktop. Revoke keys
  you no longer trust.

## 7. Troubleshooting

| Symptom | Check |
|---|---|
| Client login times out | Controller page open? License active (not expired/revoked)? Wait for the AI plugin to finish loading. |
| "rejected unsigned/stale message" in cloud log | Clocks skewed >10 min, or wrong key derivation — restart both sides. |
| Requests queue but never answer | `generateText` plugin still loading, or Perchance backend busy — check the page's own chat works. |
| Session shows offline | Idle timeout hit or client closed; it flips back online on next login/ping/message. |
| Desktop actions fail | Client's bridge/relay must be running (`server.py` stays open); check the session viewer for the action result. |
